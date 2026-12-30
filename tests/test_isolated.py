"""Programming in Preview: the stage, the operator and the live programmer never notice it."""

from dataclasses import replace

import pytest
from conftest import call, change_log, error, in_the_next_frame, spots, state

from ma3_mcp import server
from ma3_mcp.errors import MA3Error

RED = {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0}
BLUE = {"ColorRGB_R": 0, "ColorRGB_G": 0, "ColorRGB_B": 100}


QUIRKS = {
    "plain": {},
    "Preview starts with a copy": {"transfer_programmer": True},
    "sources unknown": {"no_sources": True},
}


@pytest.fixture(params=QUIRKS, ids=lambda name: name.replace(" ", "-"))
def any_console(request, stage):
    """The same test for every way the console may behave."""
    for name, value in QUIRKS[request.param].items():
        setattr(stage.quirks, name, value)
    return stage


# ---- the edit itself ----------------------------------------------------------------


def test_apply_a_preset(any_console):
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10, name="Red", fade_in=2, fade_out=0)
    assert any_console.cue_values(1, 10) == spots(range(1, 6), RED)
    assert any_console.cue_links(1, 10) == {"4.1"}
    assert any_console.sequence(1).cue(10).name == "Red"
    assert any_console.sequence(1).cue(10).part(0).times == {"cueinfade": 2, "cueoutfade": 0}
    assert (r["sequence"], r["sequence_name"], r["live_programmer"]) == (1, "Main", "unchanged")
    cue = r["cues"][0]
    assert (cue["cue"], cue["action"], cue["values"]) == (10, "created", 15)
    assert cue["change_id"]


def test_set_values(any_console):
    call(server.ma3_set_cue_values, "1 Thru 2 + 101", {"Dimmer": 80}, 10)
    assert any_console.cue_values(1, 10) == {(1, "Dimmer"): 80, (2, "Dimmer"): 80, (101, "Dimmer"): 80}


def test_values_that_the_operator_has_too(any_console):
    """The same value on the same channel must still get into the cue."""
    call(server.ma3_set_cue_values, "1 Thru 3", {"Dimmer": 55}, 10)
    assert any_console.cue_values(1, 10) == {(f, "Dimmer"): 55 for f in (1, 2, 3)}
    call(server.ma3_apply_preset_to_cue, "4.2", "1 + 2", 11)
    assert any_console.cue_values(1, 11) == spots((1, 2), BLUE)


def test_merge_into_a_cue(any_console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2)
    assert any_console.cue_values(1, 2) == {**spots(range(1, 6), BLUE), **spots(range(6, 11), RED)}
    assert any_console.sequence(1).cue(2).name == "Verse"
    assert any_console.sequence(1).cue(2).part(0).times == {"cueinfade": 2, "cueoutfade": 5}
    assert r["cues"][0]["action"] == "merged"
    assert r["cues"][0]["tracks_into"] == {"from_cue": 3, "to_cue": 4.5, "cues": 2}


def test_overwrite_a_cue(any_console):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, mode="overwrite")
    assert any_console.cue_values(1, 2) == spots(range(1, 6), BLUE)
    assert r["cues"][0]["action"] == "overwritten"


def test_several_cues(any_console):
    r = call(server.ma3_program_cues, [
        {"cue": 10, "name": "A", "fade_in": 3, "looks": [
            {"fixtures": "1 Thru 7", "presets": ["4.1", "2.1"], "values": {"Dimmer": 80}},
            {"fixtures": "Group 3", "values": {"ColorRGB_R": 20, "Dimmer": 60}},
        ]},
        {"cue": 11, "looks": [{"fixtures": "1 Thru 5", "presets": ["Blue"]}], "trigger_type": "Follow", "trigger_time": 1.5},
        {"cue": 11, "part": 1, "name": "Slow", "fade_in": 9, "looks": [{"fixtures": "6 + 7", "presets": ["Blue"]}]},
    ])
    assert [c["values"] for c in r["cues"]] == [47, 15, 6]
    values = any_console.cue_values(1, 10)
    assert values[(3, "Dimmer")] == 80 and values[(3, "Pan")] == 50 and values[(3, "ColorRGB_R")] == 100
    assert values[("201.4", "ColorRGB_R")] == 20 and values[(201, "Dimmer")] == 60
    assert any_console.cue_links(1, 10) == {"4.1", "2.1", ""}
    # Nothing of the cue before gets into the next one.
    assert any_console.cue_values(1, 11) == spots(range(1, 6), BLUE)
    assert any_console.cue_values(1, 11, 1) == spots((6, 7), BLUE)
    cue = any_console.sequence(1).cue(11)
    # The console names the cue after its preset.
    assert (cue.trigger, cue.trigger_time, cue.name, cue.part(1).name) == ("Follow", 1.5, "[Blue]", "Slow")
    assert cue.part(1).times == {"cueinfade": 9} and cue.part(0).times == {}


def test_later_looks_win(stage):
    call(server.ma3_program_cues, [{"cue": 10, "looks": [
        {"fixtures": "1 Thru 5", "presets": ["4.1"]}, {"fixtures": "2", "presets": ["4.2"]}, {"fixtures": "3", "values": {"ColorRGB_G": 30}},
    ]}])
    assert stage.cue_values(1, 10) == {**spots((1, 4, 5), RED), **spots((2,), BLUE), **spots((3,), {**RED, "ColorRGB_G": 30})}


def test_values_on_top_of_a_preset(any_console):
    """The programmer goes on showing the preset on a value that was changed by hand. The cue does not hold that link."""
    r = call(server.ma3_program_cues, [{"cue": 10, "looks": [{"fixtures": "1", "presets": ["4.1"], "values": {"ColorRGB_G": 30}}]}])
    assert any_console.cue_values(1, 10) == spots((1,), {**RED, "ColorRGB_G": 30})
    assert any_console.cue_presets(1, 10) == spots((1,), {"ColorRGB_R": "4.1", "ColorRGB_G": "", "ColorRGB_B": "4.1"})
    assert "warnings" not in r


def test_phasers(stage):
    stage.add_preset("21.5", "Chase", {"Dimmer": (0, 100)})
    r = call(server.ma3_apply_preset_to_cue, "21.5", "1 Thru 3", 10)
    assert stage.cue_values(1, 10) == {(f, "Dimmer"): (0, 100) for f in (1, 2, 3)}
    assert "warnings" not in r
    # The console puts a value into the first step of a phaser. That is not the fixed value that was asked for.
    e = error(server.ma3_program_cues, [{"cue": 11, "looks": [{"fixtures": "1", "presets": ["21.5"], "values": {"Dimmer": 50}}]}])
    assert (e.code, e.ran) == ("not_applied", "no") and "a phaser with 2 steps" in str(e)
    assert stage.sequence(1).cue(11) is None


def test_fixtures_inside_of_others(stage):
    """A grouping fixture has no channels, only other fixtures. And cells can have cells."""
    truss = stage.add_fixture(401, "Truss", ())
    stage.add_fixture(402, "Wash", parent=truss)
    stage.add_fixture(403, "Blinder", ("Dimmer",), cells=[3, 1], parent=truss)
    call(server.ma3_apply_preset_to_cue, "4.1", "401", 10)
    assert stage.cue_values(1, 10) == spots((402, "403.1.1", "403.1.2", "403.1.3", "403.2.1"), RED)
    r = call(server.ma3_get_cue_values, 10)
    fixtures = r["parts"][0]["values"][0]["fixtures"]
    assert fixtures == "402 + 403.1.1 Thru 3 + 403.2.1"
    call(server.ma3_apply_preset_to_cue, "4.2", fixtures, 11)
    assert stage.cue_values(1, 11) == spots((402, "403.1.1", "403.1.2", "403.1.3", "403.2.1"), BLUE)


@pytest.mark.parametrize("seconds", [59.5, 60, 90, 3600, 100000])
def test_long_times(stage, seconds):
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10, fade_in=90000) if seconds > 86400 else None
    seconds = min(seconds, 86400)
    r = call(server.ma3_program_cues, [{"cue": 10, "looks": [{"fixtures": "1", "presets": ["4.1"]}], "fade_in": seconds,
                                        "trigger_type": "Time", "trigger_time": seconds}])
    assert r["cues"][0]["action"] == "created" and (e is None or e.code == "bad_argument")
    cue = stage.sequence(1).cue(10)
    assert (cue.trigger_time, cue.part(0).times) == (seconds, {"cueinfade": seconds})
    r = call(server.ma3_get_cue_contents, 10)
    assert (r["fade_in"], r["trigger_time"]) == (seconds, seconds)


def test_the_store_settings_of_the_user_do_not_matter(any_console):
    """Settings that people really have. Without the options of our Store they would decide what gets into the cue."""
    any_console.agent.profile.StorePreferences._props.update(storesource="Output", channelfilter="Active For Selected", cueonly="On")
    call(server.ma3_get_cue_values, 2)
    call(server.ma3_program_cues, [{"cue": 2, "looks": [{"fixtures": "1", "presets": ["4.2"]}, {"fixtures": "2", "values": {"Dimmer": 30}}]}])
    assert any_console.cue_values(1, 2) == {**spots(range(1, 11), RED), **spots((1,), BLUE), (2, "Dimmer"): 30}
    assert any_console.cue_values(1, 3) == {(f, "Dimmer"): 100 for f in range(1, 11)}


def test_a_store_that_loses_the_link_to_the_preset(stage):
    """The values are right, but the cue will not follow the preset. That has to be said."""
    def unlink():
        for v in stage.sequence(1).cue(10).part(0).values.values():
            v.preset = None

    stage.after("^Store Sequence 1 Cue 10", unlink)
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10)
    assert "15 values in cue 10 in sequence 1 are stored without the link to their preset" in r["warnings"][0]


def test_the_set_command_is_ignored(stage):
    """Then the values are written to the objects directly."""
    stage.quirks.ignore_set = "command"
    r = call(server.ma3_program_cues, [{"cue": 10, "name": "New", "looks": [{"fixtures": "1", "presets": ["4.1"]}], "fade_in": 2, "fade_out": 0,
                                        "trigger_type": "Follow", "trigger_time": 1}])
    cue = stage.sequence(1).cue(10)
    assert (cue.name, cue.part(0).times, cue.trigger, cue.trigger_time) == ("New", {"cueinfade": 2, "cueoutfade": 0}, "Follow", 1)
    assert "warnings" not in r


def test_every_part_of_a_fixture_list_counts(stage):
    """Once there are values in the programmer, the console replaces the selection unless it is told to add to it."""
    call(server.ma3_program_cues, [{"cue": 10, "looks": [
        {"fixtures": "1 + 3 + Group 3", "presets": ["4.1"]},
        {"fixtures": "5 + 201.2 + Group 2", "values": {"Dimmer": 30}},
        {"fixtures": "7 + 9", "presets": ["4.2"]},
    ]}])
    assert stage.cue_values(1, 10) == {
        **spots((1, 3, "201.1", "201.2", "201.3", "201.4"), RED), **spots((7, 9), BLUE),
        **spots((5, 101, 102, 103, 104, 201), {"Dimmer": 30})}  # a cell without a dimmer passes it on to its fixture


def test_the_console_replaces_the_selection_anyway(stage):
    stage.quirks.plus_replaces = True
    call(server.ma3_apply_preset_to_cue, "4.1", "1 + 3", 9)  # nothing is active yet, so this works
    e = error(server.ma3_program_cues, [{"cue": 10, "looks": [
        {"fixtures": "1 Thru 5", "presets": ["4.1"]}, {"fixtures": "6 + 7", "presets": ["4.2"]}]}])
    assert (e.code, e.ran) == ("not_applied", "no") and "Fixture 7" in str(e)
    assert stage.sequence(1).cue(10) is None


def test_a_new_sequence(stage):
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1", 1, sequence=50)
    assert r["cues"][0]["new_sequence"] is True
    assert stage.cue_values(50, 1) == spots((1,), RED)


def test_a_new_part_of_a_cue(stage):
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1", 3, part=2, name="Color")
    assert r["cues"][0]["action"] == "part added"
    assert stage.cue_values(1, 3, 2) == spots((1,), RED)
    assert len(stage.cue_values(1, 3)) == 10


def test_fixtures_without_values_are_listed(stage):
    r = call(server.ma3_apply_preset_to_cue, "Specials", "1 Thru 5", 10)
    assert r["cues"][0]["fixtures_without_values"] == "4 + 5"
    assert len(stage.cue_values(1, 10)) == 6


@pytest.mark.parametrize("asked, others", [
    ({"ColorRGB_R": 20}, ["ColorRGB_B", "ColorRGB_G"]), ({"Pan": 20}, ["Tilt"]), ({"Pan": 20, "Tilt": 30}, None), ({"Dimmer": 20}, None),
])
def test_only_what_was_asked_for_gets_into_the_cue(any_console, asked, others):
    """MA3 activates whole groups: Tilt together with Pan, and the other colors. Nobody asked for those."""
    r = call(server.ma3_set_cue_values, "1", asked, 10, dry_run=True)
    assert r["cues"][0]["values_stored"] == [{"fixtures": "1", "attributes": asked}]
    r = call(server.ma3_set_cue_values, "1", asked, 10)
    assert any_console.cue_values(1, 10) == spots((1,), asked)
    assert r["cues"][0].get("untouched") == others


def test_a_group_that_the_cue_has_already(stage):
    """A new pan for some fixtures leaves the tilt alone that they have in the cue."""
    call(server.ma3_apply_preset_to_cue, "2.1", "1 Thru 3", 10)
    call(server.ma3_set_cue_values, "2", {"Pan": 20}, 10)
    assert stage.cue_values(1, 10) == {**spots((1, 2, 3), {"Pan": 50, "Tilt": 50}), (2, "Pan"): 20}
    assert stage.cue_presets(1, 10) == {**spots((1, 2, 3), {"Pan": "2.1", "Tilt": "2.1"}), (2, "Pan"): ""}


def test_dry_run_changes_nothing(any_console, folder):
    before = any_console.cue_values(1, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 5", 2, dry_run=True)
    cue = r["cues"][0]
    assert (r["dry_run"], cue["action"], cue["values"]) == (True, "would merge", 15)
    assert cue["values_stored"][0]["preset"] == "4.2 Blue"
    assert "not read" in cue["would_stop"]
    assert any_console.cue_values(1, 2) == before
    assert any_console.sent("^(Store|Set|Copy|Delete)") == []
    assert change_log(any_console) == []


# ---- things that are wrong with the request -------------------------------------------


@pytest.mark.parametrize("args, code", [
    (("9.9", "1", 10), "not_found"),
    (("Nope", "1", 10), "not_found"),
    (("", "1", 10), "bad_argument"),
    (("4.1", "999", 10), "not_found"),
    (("4.1", "1 ; Go+", 10), "bad_argument"),
    (("4.1", "Group 2", 10), "nothing_applied"),
    (("4.1", "1", 0), "bad_argument"),
    (("4.1", "1", 1.2345), "bad_argument"),
])
def test_bad_requests_store_nothing(stage, args, code):
    e = error(server.ma3_apply_preset_to_cue, *args)
    assert (e.code, e.ran) == (code, "no"), str(e)
    assert stage.sequence(1).cue(10) is None
    assert stage.sent("^Store") == []


def test_everything_is_checked_before_the_first_cue_is_stored(stage):
    looks = [{"fixtures": "1", "presets": ["4.1"]}]
    e = error(server.ma3_program_cues, [{"cue": 10, "looks": looks}, {"cue": 11, "looks": [{"fixtures": "1", "presets": ["9.9"]}]}])
    assert (e.code, e.ran) == ("not_found", "no")
    e = error(server.ma3_program_cues, [{"cue": 10, "looks": looks}, {"cue": 10, "looks": looks}])
    assert "twice" in str(e)
    assert stage.sent("^Preview") == []


def test_ambiguous_preset_names(stage):
    stage.add_preset("21.2", "Red", {"Dimmer": 1})
    e = error(server.ma3_apply_preset_to_cue, "Red", "1", 10)
    assert e.code == "ambiguous" and "4.1, 21.2" in str(e)


def test_the_backup_sequence_is_not_for_cues(stage):
    call(server.ma3_get_cue_values, 2)
    r = call(server.ma3_apply_preset_to_cue, "4.2", "1", 2)
    backup = r["cues"][0]["backup"]["sequence"]
    assert error(server.ma3_apply_preset_to_cue, "4.2", "1", 1, sequence=backup, override=True).code == "bad_argument"


# ---- things that go wrong at the console -------------------------------------------------


def test_the_console_does_not_go_into_preview(stage):
    stage.quirks.preview_stuck = "on"
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert (e.code, e.ran) == ("preview_failed", "no")
    assert "needs_recovery" not in call(server.ma3_status)


def test_the_store_is_refused(stage):
    stage.answer("^Store", "Cannot Create Object")
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert e.code == "ma3_refused" and "Cannot Create Object" in str(e)


def test_the_store_saves_nothing(stage):
    stage.quirks.store_nothing = True
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert (e.code, e.ran) == ("stored_empty", "yes")
    call(server.ma3_undo_change, e.change_id)
    assert stage.sequence(1).cue(10) is None


def test_somebody_adds_a_value_at_this_station(stage):
    """As the user of the agent, in the frame before the store. Then it is stored too, and that has to be said."""
    stage.before("^Store Sequence 1 Cue 10 ", lambda: [stage.agent.cmd(text) for text in ("ClearSelection", "Fixture 5 At 20")])
    e = error(server.ma3_apply_preset_to_cue, "2.1", "9", 10)
    assert (e.code, e.ran) == ("stored_wrong", "yes")
    assert "1 values are in it that do not belong to this edit" in str(e)
    assert "Somebody changed it since (values)" in str(error(server.ma3_undo_change, e.change_id))
    call(server.ma3_undo_change, e.change_id, override=True)
    assert stage.sequence(1).cue(10) is None


@pytest.mark.parametrize("change, problem", [
    (lambda values, ui: values.pop(ui), "1 values are missing"),
    (lambda values, ui: values.update({ui: replace(values[ui], level=33)}), "1 values are different"),
])
def test_the_store_does_not_save_what_was_programmed(stage, change, problem):
    ui = stage.ui(2, "ColorRGB_G")
    stage.after("^Store Sequence 1 Cue 10", lambda: change(stage.sequence(1).cue(10).part(0).values, ui))
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 3", 10)
    assert (e.code, e.ran) == ("stored_wrong", "yes")
    assert problem in str(e) and e.change_id


def test_the_name_does_not_stick(stage):
    stage.quirks.ignore_set = "always"
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1", 10, name="My name")
    assert 'named it "[Red]" instead of "My name"' in " ".join(r["warnings"])
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 11, fade_in=3)
    assert e.code == "not_applied" and "CueInFade" in str(e)
    assert e.change_id


@pytest.mark.parametrize("where", ["^ClearSelection", "^Fixture", "^At Preset"])
def test_somebody_leaves_preview_in_the_middle(stage, where):
    """What comes next would go to the stage, so nothing may be sent any more."""
    def leave():
        stage.agent.profile.in_preview = False

    stage.after(where, leave)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert (e.code, e.ran) == ("left_preview", "no")
    assert stage.sequence(1).cue(10) is None


def test_somebody_leaves_preview_before_the_edit_starts(stage):
    """The first thing it does there is ClearAll."""
    stage.seconds_per_read = 0.001  # so that reading takes several frames
    frames = []

    def leave():
        if stage.agent.profile.in_preview:
            frames.append(1)
            stage.agent.profile.in_preview = len(frames) < 3

    stage.on_frame.append(leave)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert (e.code, e.ran) == ("left_preview", "no")
    assert stage.sent() == ["Preview On"]
    assert "needs_recovery" not in call(server.ma3_status)


def test_somebody_leaves_preview_after_the_store(stage):
    """In any frame from there on: ClearAll never goes to the live programmer, and nothing stays in Preview."""
    stage.seconds_per_read = 0.001
    live, left, again = stage.agent.live, [0], 0

    def leave():
        if left[0] and any(text.startswith("Store") for text in stage.sent()):
            left[0] -= 1
            stage.agent.profile.in_preview = stage.agent.profile.in_preview and left[0] > 0

    stage.on_frame.append(leave)
    for frame in range(1, 500):
        stage.commands.clear()
        left[0] = frame
        try:
            call(server.ma3_apply_preset_to_cue, "4.1", "1", 10 + frame)
        except MA3Error as e:
            assert e.ran == "yes" and e.code == "left_preview"
        assert stage.agent.live == live and stage.agent.previewed == {}
        assert "needs_recovery" not in call(server.ma3_status)
        again += len(stage.sent("^Preview On")) - 1  # to clear what was still in there
        if left[0]:
            break  # the edit was finished before that
    assert frame > 15 and again > 3


@pytest.mark.parametrize("where", ["^Preview On", "^ClearSelection", "^Fixture", "^At Preset", "^Store"])
@pytest.mark.parametrize("in_preview", [False, True])
def test_somebody_else_logs_in_at_the_station_in_the_middle(stage, where, in_preview):
    """Everything that follows, also the cleanup, would go to their programmer."""
    if in_preview:
        stage.operator.cmd("Preview On")
        stage.commands.clear()
    theirs = stage.operator.previewed

    def log_in():
        stage.station = stage.operator

    stage.after(where, log_in)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 2 + 7", 10)
    if where == "^Store":
        assert (e.code, e.ran) == ("cleanup_failed", "yes") and "The edit itself was made" in str(e)
    else:
        assert (e.code, e.ran) == ("wrong_user", "no") and "run ma3_recover as soon as this is solved" in str(e)
    assert str(e).count("user LD is logged in at this station now") == 1
    assert error(server.ma3_recover).code == "wrong_user"
    assert "needs_recovery" in call(server.ma3_status)
    assert [text for user, _, text in stage.commands if user == "LD"] == []
    assert stage.operator.previewed == theirs

    stage.station = stage.agent
    assert call(server.ma3_recover)["recovered"] is True
    assert "needs_recovery" not in call(server.ma3_status)


def test_somebody_else_logs_in_before_the_name_is_set(stage):
    """What is left to do is not done in another way either."""
    def log_in():
        stage.station = stage.operator

    stage.after("^Store", log_in)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10, name="My name", fade_in=2)
    assert (e.code, e.ran) == ("wrong_user", "yes") and e.change_id
    assert stage.sequence(1).cue(10).name != "My name"
    stage.station = stage.agent
    call(server.ma3_recover)
    call(server.ma3_undo_change, e.change_id)
    assert stage.sequence(1).cue(10) is None


def test_the_plugin_starts_again_as_somebody_else_after_an_interrupted_edit(stage):
    def log_in():
        stage.station = stage.operator

    stage.after("^At Preset", log_in)
    error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    left = stage.agent.previewed
    assert left
    stage.call("stop")
    stage.wait(lambda: not stage.calls)
    stage.call()
    assert "needs_recovery" in call(server.ma3_status)
    r = call(server.ma3_recover)
    assert r["recovered"] is False
    assert "still be in the Preview programmer of user MCP" in r["warnings"][0]
    assert any("still be in the Preview programmer of user MCP" in m for m in stage.messages)
    assert "needs_recovery" not in call(server.ma3_status)
    assert stage.agent.previewed == left and [text for user, _, text in stage.commands if user == "LD"] == []
    stage.agent.cmd("ClearAll")
    stage.agent.cmd("Preview Off")


@pytest.mark.parametrize("where", ["^Preview On", "^ClearSelection", "^Fixture", "^At Preset", "^Store"])
@pytest.mark.parametrize("how", ["locked", "stopped", "show_changed"])
def test_the_operator_stops_the_agent(stage, where, how):
    def stop():
        if how == "locked":
            stage.global_vars.data["MCP_MODE"] = "read"
        elif how == "stopped":
            stage.lua.globals().MCP_SERVER_STATE.stop = True
        else:
            stage.socket._props["showfile"] = "other_show"

    stage.after(where, stop)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert e.code == how
    assert e.ran == ("yes" if where == "^Store" else "no")
    assert stage.lua.globals().MCP_SERVER_STATE.needsRecovery is None


# ---- cleaning up ----------------------------------------------------------------------


@pytest.mark.parametrize("quirks", QUIRKS.values(), ids=lambda q: "-".join(f"{k}" for k in q) or "plain")
@pytest.mark.parametrize("where", ["^Preview On", "^Fixture", "^At Preset", "^Store"])
def test_recovery_after_a_crash(stage, impatient, where, quirks):
    for name, value in quirks.items():
        setattr(stage.quirks, name, value)
    call(server.ma3_status)
    stage.after(where, stage.kill)
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10)
    assert e.ran == "unknown"
    stage.wait(lambda: not stage.calls)
    assert stage.agent.env.name == "Preview"

    stage.call()
    r = call(server.ma3_status)
    assert "interrupted" in r["needs_recovery"]
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 11)
    assert (e.code, e.ran) == ("needs_recovery", "no")

    r = call(server.ma3_recover)
    assert r["recovered"] is True and "cue 10" in r["interrupted"]
    assert "needs_recovery" not in call(server.ma3_status)
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 11)
    assert stage.cue_values(1, 11) == spots((1,), RED)


def test_every_edit_waits_for_the_recovery(console, impatient):
    """Until then the values of the interrupted edit could still get into a cue."""
    change = call(server.ma3_apply_preset_to_cue, "4.1", "1", 9)["cues"][0]["change_id"]
    console.after("^At Preset", console.kill)
    error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    console.call()
    console.wait(lambda: console.calls)
    assert "needs_recovery" in call(server.ma3_status)
    for cue in (1, 2):
        call(server.ma3_get_cue_values, cue)
    before = state(console)
    for tool, args in (
        (server.ma3_apply_preset_to_cue, ("4.2", "1", 2)), (server.ma3_store_cue, (11,)), (server.ma3_set_cue_timing, (2, 0, 8)),
        (server.ma3_set_cue_trigger, (2, "Time", 1)), (server.ma3_delete_cue, (2,)), (server.ma3_undo_change, (change,)),
    ):
        e = error(tool, *args)
        assert (e.code, e.ran) == ("needs_recovery", "no"), tool.__name__
    assert state(console) == before
    call(server.ma3_recover)
    call(server.ma3_set_cue_timing, 2, fade_in=8)


def test_nothing_to_recover(stage):
    assert call(server.ma3_recover)["recovered"] is False


def test_clearing_fails(stage):
    stage.quirks.clear_fails = True
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10, dry_run=True)
    assert (e.code, e.ran) == ("cleanup_failed", "no") and "Nothing was stored" in str(e)
    stage.quirks.clear_fails = False
    call(server.ma3_recover)
    stage.quirks.clear_fails = True
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10)
    assert (e.code, e.ran) == ("cleanup_failed", "yes")
    assert "The edit itself was made" in str(e) and "15 values" in str(e)
    assert '"cue":10' in str(e)
    assert "could not be cleared" in call(server.ma3_status)["needs_recovery"]
    assert error(server.ma3_apply_preset_to_cue, "4.1", "1", 11).code == "needs_recovery"
    stage.quirks.clear_fails = False
    assert call(server.ma3_recover)["recovered"] is True


def test_a_recovery_that_clears_nothing(stage):
    """What stays visible looks like the work of somebody else, so nothing happens to it."""
    stage.quirks.clear_fails = True
    error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10, dry_run=True)
    assert call(server.ma3_recover)["cleared"] == 0
    assert error(server.ma3_apply_preset_to_cue, "4.1", "1", 11).code == "preview_in_use"
    stage.quirks.clear_fails = False
    for text in ("Preview On", "ClearAll", "Preview Off"):
        stage.agent.cmd(text)
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 11)


def test_the_console_does_not_leave_preview(stage):
    stage.quirks.preview_stuck = "off"
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 5", 10)
    assert e.code == "cleanup_failed" and "The edit itself was made. The cleanup did not finish: the console did not leave Preview" in str(e)
    stage.quirks.preview_stuck = ""
    assert call(server.ma3_recover)["recovered"] is True


@pytest.mark.parametrize("tool, args", [(server.ma3_delete_cue, (2,)), (server.ma3_apply_preset_to_cue, ("4.2", "1", 2))])
def test_the_console_does_not_leave_preview_before_the_edit(stage, tool, args):
    """The first change of a show creates the backup sequence, in Preview. The cue itself was not touched then."""
    call(server.ma3_get_cue_values, 2)
    before = state(stage)
    stage.quirks.preview_stuck = "off"
    e = error(tool, *args)
    assert e.code == "cleanup_failed" and "Your cue was not changed yet" in str(e)
    assert state(stage) == before
    stage.quirks.preview_stuck = ""
    call(server.ma3_recover)


def test_the_console_does_not_leave_preview_between_two_cues(stage):
    """Cue 2 writes into cue 3 (Cue Only), and cue 3 needs a backup after that. So Preview is left in between."""
    call(server.ma3_get_cue_values, 4.5)
    call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 4.5)  # now there is a backup sequence
    for cue in (2, 3):
        call(server.ma3_get_cue_values, cue)
    before = state(stage)
    stage.after("^Store Sequence 1 Cue 2 ", lambda: setattr(stage.quirks, "preview_stuck", "off"))
    e = error(server.ma3_program_cues, [
        {"cue": 2, "cue_only": True, "looks": [{"fixtures": "1", "values": {"Dimmer": 11}}]},
        {"cue": 3, "looks": [{"fixtures": "2", "values": {"Dimmer": 12}}]}])
    assert (e.code, e.ran) == ("cleanup_failed", "yes") and "1 of 2 cues were stored. The cleanup did not finish" in str(e)
    assert [c["cue"] for c in e.result["cues"]] == [2]
    assert {k for k, v in state(stage).items() if v != before[k]} == {2000}
    stage.quirks.preview_stuck = ""
    call(server.ma3_recover)


# ---- Preview of somebody else -------------------------------------------------------------


def test_the_station_is_in_preview_already(console):
    console.agent.cmd("Preview On")
    console.agent.cmd("Fixture 1 At 70")
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    assert (e.code, e.ran) == ("in_preview", "no")
    assert console.agent.previewed == {(1, "Dimmer"): 70}
    assert error(server.ma3_recover).code == "in_preview"


def test_the_operator_has_values_in_preview(stage):
    """Everybody has a Preview programmer. But MA3 keeps only one value for each channel, whoever set it."""
    e = error(server.ma3_apply_preset_to_cue, "4.1", "7 + 8", 10)
    assert (e.code, e.ran, e.retry_safe) == ("preview_in_use", "no", True)
    assert "Another user is working in Preview with the same fixtures and has a value there, for example Dimmer of fixture 8" in str(e)
    assert stage.sent("^At|^Store") == [] and stage.sequence(1).cue(10) is None


def in_preview(console, *commands):
    """Something that the operator does in Preview."""
    return lambda: [console.operator.cmd(text) for text in ("Preview On", *commands, "Preview Off")]


def test_the_operator_starts_to_work_in_preview_meanwhile(stage):
    """With another attribute of the same fixture. Nothing happens to that value, and it does not get into the cue."""
    in_the_next_frame(stage, "^At Preset", in_preview(stage, "Fixture 1 At 12"))
    call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 2 + 5", 10)
    assert stage.cue_values(1, 10) == spots((1, 2, 5), RED)
    assert stage.operator.previewed == {(1, "Dimmer"): 12, (8, "Dimmer"): 12}
    in_preview(stage, "ClearAll", "Fixture 8 At 12")()


def test_the_operator_takes_a_channel_in_preview(stage):
    """They set a color of the same fixture. Now it is theirs, and our store would not have it."""
    in_the_next_frame(stage, "^At Preset", in_preview(stage, "Fixture 1", 'Attribute "ColorRGB_G" At Percent 44'))
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 2 + 5", 10)
    assert (e.code, e.ran, e.retry_safe) == ("lost", "no", True)
    assert stage.sequence(1).cue(10) is None and stage.operator.previewed[(1, "ColorRGB_G")] == 44
    in_preview(stage, "ClearAll", "Fixture 8 At 12")()


def test_the_operator_starts_to_work_in_preview_between_two_cues(stage):
    in_the_next_frame(stage, "^Store Sequence 1 Cue 10", in_preview(stage, "Fixture 2 At 12"))
    e = error(server.ma3_program_cues, [
        {"cue": 10, "looks": [{"fixtures": "1", "values": {"Dimmer": 20}}]}, {"cue": 11, "looks": [{"fixtures": "2", "values": {"Dimmer": 30}}]}])
    assert e.code == "preview_in_use" and "Stopped at cue 11 (2 of 2): Another user is working in Preview" in str(e)
    assert [c["cue"] for c in e.result["cues"]] == [10]
    assert stage.operator.previewed == {(2, "Dimmer"): 12, (8, "Dimmer"): 12}
    assert stage.sequence(1).cue(11) is None
    in_preview(stage, "ClearAll", "Fixture 8 At 12")()


# ---- a profile that somebody else uses too ----------------------------------------------------


@pytest.fixture
def shared(console):
    """Another user has the profile of the agent, and with it the same programmer and Preview."""
    colleague = console.add_user("Second operator", "MCP")
    for text in ("Fixture 9", "At 33"):
        colleague.cmd(text)
    console.commands.clear()
    console.stage_changes.clear()
    return console


CHANGING = [
    (server.ma3_apply_preset_to_cue, ("4.1", "1", 10)), (server.ma3_set_cue_values, ("1", {"Dimmer": 50}, 10)),
    (server.ma3_store_cue, (10,)), (server.ma3_set_cue_timing, (1, 0, 2)), (server.ma3_set_cue_trigger, (2, "Time", 1)),
    (server.ma3_delete_cue, (2,)), (server.ma3_select, ("1",)), (server.ma3_set_attribute, ("Dimmer", 50)),
    (server.ma3_clear_programmer, ()), (server.ma3_command, ("Fixture 1",)), (server.ma3_command, ("ClearAll",)),
    (server.ma3_command, ("Store Sequence 1 Cue 10 /NC",)), (server.ma3_command, ('Off Attribute "Dimmer"',)), (server.ma3_command, ("Go+ Sequence 1",)),
]


@pytest.mark.parametrize("tool, args", CHANGING)
def test_nothing_is_programmed_in_a_shared_profile(shared, tool, args):
    """Even clearing would take away what the colleague is working on."""
    shared.global_vars.data["MCP_MODE"] = "full"
    for cue in (1, 2):
        call(server.ma3_get_cue_values, cue)
    before = [shared.cue_values(1, cue) for cue in (1, 2, 3, 10)]
    e = error(tool, *args)
    assert (e.code, e.ran) == ("shared_profile", "no") and "Second operator" in str(e)
    assert shared.sent() == [] and shared.stage_changes == []
    assert [shared.cue_values(1, cue) for cue in (1, 2, 3, 10)] == before


def test_playback_does_not_need_a_profile_of_its_own(shared):
    """These tools never use the programmer."""
    shared.global_vars.data["MCP_MODE"] = "full"
    call(server.ma3_goto_cue, 1, 1)
    call(server.ma3_playback, "go")
    assert shared.sequence(1).current.no == 2000


def test_status_and_whoami_tell_about_a_shared_profile(shared):
    r = call(server.ma3_whoami)
    assert r["profile_shared_with"] == ["Second operator"]
    assert len(r["warnings"]) == 1 and "Nothing can be programmed" in r["warnings"][0]
    assert "Nothing can be programmed" in call(server.ma3_status)["warnings"][0]
    # Reading does no harm.
    assert call(server.ma3_get_cue_values, 1)["cue"] == 1


@pytest.mark.parametrize("status", ["Standalone", "IdleMaster"])
def test_a_shared_profile_does_not_matter_without_other_stations(shared, status):
    """The default users of a show file share one profile."""
    shared.socket._props["status"] = status
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 11)
    assert "warnings" not in call(server.ma3_status)
    r = call(server.ma3_whoami)
    assert "as long as nobody works as them at another station" in r["warnings"][0]


def test_the_operator_can_allow_a_shared_profile(shared):
    assert shared.operator.cmd('SetGlobalVariable "MCP_SHARED_PROFILE" "yes"') == "OK"
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 11)
    assert "warnings" not in call(server.ma3_status)
    shared.operator.cmd('SetGlobalVariable "MCP_SHARED_PROFILE" "no"')
    assert error(server.ma3_apply_preset_to_cue, "4.1", "1", 12).code == "shared_profile"


@pytest.mark.parametrize("command", ['SetGlobalVariable "MCP_SHARED_PROFILE" "yes"', 'SetGlobalVariable mcp_shared_profile yes',
                                     'SetGlobalVariable "MCP_SETUP" "yes"'])
def test_the_agent_cannot_allow_it_itself(shared, command):
    """The error message contains the command, so an agent with full access could be tempted."""
    shared.global_vars.data["MCP_SETUP"] = "no"
    e = error(server.ma3_command, command)
    assert (e.code, e.ran) == ("locked", "no") and "Ask them" in str(e)
    assert "MCP_SHARED_PROFILE" not in shared.global_vars.data and shared.global_vars.data["MCP_SETUP"] == "no"


# ---- batches that stop ----------------------------------------------------------------------------


def test_a_batch_stops_at_the_first_problem(stage):
    stage.answer("^Store Sequence 1 Cue 11", "Cannot Create Object")
    looks = [{"fixtures": "1", "presets": ["4.1"]}]
    e = error(server.ma3_program_cues, [{"cue": c, "looks": looks} for c in (10, 11, 12)])
    assert "Stopped at cue 11 (2 of 3)" in str(e) and "The 1 before it were stored" in str(e)
    assert [c["cue"] for c in e.result["cues"]] == [10]
    assert '"cue":10' in str(e)
    assert stage.sequence(1).cue(10) and not stage.sequence(1).cue(12)
    call(server.ma3_undo_change, e.result["cues"][0]["change_id"])
    assert not stage.sequence(1).cue(10)
