"""The script that checks a real console: it has to ask first, touch nothing else, and clean up."""

import itertools
import json

import pytest
from conftest import call
from fake_ma3 import Cue, Show

from ma3_mcp import server, test_endpoints
from ma3_mcp.errors import MA3Error


@pytest.fixture
def check(console, tmp_path, monkeypatch, capsys):
    """Runs the script against the fake console. Nobody is there to answer unless a test says so."""
    monkeypatch.setattr(test_endpoints.time, "sleep", lambda seconds: None)
    report = tmp_path / "report.json"
    console.operator.cmd("Assign Sequence 5 At Page 1.201")

    def nobody(prompt):
        raise EOFError

    def start(*arguments, answer=nobody):
        monkeypatch.setattr("builtins.input", answer)
        code = test_endpoints.main([*arguments, "--report", str(report)])
        return code, capsys.readouterr().out, json.loads(report.read_text()) if report.exists() else None

    return start


def rest_of_the_show(console):
    """Everything that the script must leave alone."""
    cues = {(s.no, c.no): (c.name, console.cue_values(s.no, c.no / 1000))
            for s in console.pool.Sequences._kids if s.no not in (9990, 9900) for c in s.cues}
    return cues, console.stage(), console.operator.live, console.agent.live, console.agent.previewed


def test_nothing_happens_without_live(folder, monkeypatch, capsys):
    def request(*_, **__):
        raise AssertionError("the console was asked")

    monkeypatch.setattr(server.connection, "request", request)
    for arguments in ([], ["--auto"], ["--show", "tour_2026", "--stage"]):
        assert test_endpoints.main(arguments) == 2
        assert "Nothing was done" in capsys.readouterr().out
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("arguments, answer", [
    (["--auto"], None), (["--auto", "--show", "other show"], None), ([], lambda prompt: "Tour"), (["--auto"], lambda prompt: ""),
])
def test_the_name_of_the_show_is_needed(console, check, arguments, answer):
    code, text, _ = check("--live", *arguments, **({"answer": answer} if answer else {}))
    assert code == 1 and "STOPPED" in text
    assert console.sequence(9990) is None and console.sent() == []


@pytest.mark.parametrize("mode", ["program", "full"])
def test_the_whole_check(console, check, mode):
    console.global_vars.data["MCP_MODE"] = mode
    before = rest_of_the_show(console)
    code, text, report = check("--live", "--auto", "--show", "tour_2026", "--stage", "--probe")
    assert code == 0, text
    assert ("ma3_playback off" in text) == (mode == "full")
    assert ("understood: {'TrackingDistance': '3', 'Release': 'Yes'}" in text) == (mode == "full")
    assert ("Release and tracking distance were not tried" in text) == (mode == "program")
    assert "MA3 does not keep the 2 values that the overwrite took out, and the tool tells it" in text
    assert "ok    cue only, with an attribute that is new in the sequence: Pan: cue 2 looks as before" in text
    assert "Delete Sequence 9990" in text
    assert console.sequence(9990).cues == []
    assert rest_of_the_show(console) == before
    assert not any(cue.name == "Check 1" for cue in console.sequence(1).cues)
    raw = report["facts"]["programmer"]
    assert [raw[when]["count"] for when in ("our own values", "our own values after the store")] == [2, 2]
    masks = [raw[when]["rows"][0]["value"]["mask_active_value"] for when in ("our own values", "our own values after the store")]
    assert masks == [2, 0]
    assert raw["our own values"]["part"]["rows"][0]["step"]["absolute"] == 25


def test_a_sequence_that_exists_is_not_used(console, check):
    before = rest_of_the_show(console)
    code, text, _ = check("--live", "--auto", "--show", "tour_2026", "--sequence", "5")
    assert code == 1 and "Sequence 5 exists already" in text
    assert rest_of_the_show(console) == before and console.sent("^(Store|Delete|Copy)") == []


@pytest.mark.parametrize("quirk, failed", [
    ({"store_foreign": True}, None), ({"store_nothing": True}, "ma3_set_cue_values"), ({"copy_drops": True}, "change a value, then undo"),
    ({"ignore_set": "always"}, "ma3_set_cue_values"), ({"clear_fails": True}, "values in Preview stay off the stage"),
    ({"cue_only_keeps_removed": True}, None),
    ({"cue_only_keeps_new": False}, "cue only, with an attribute that is new in the sequence"),
])
def test_a_console_that_behaves_differently(console, check, quirk, failed):
    for name, value in quirk.items():
        setattr(console.quirks, name, value)
    before = rest_of_the_show(console)[:4]
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    problems = [r["check"] for r in report["results"] if not r["ok"]]
    assert (code, problems[:1]) == ((1, [failed]) if failed else (0, [])), text
    assert rest_of_the_show(console)[:4] == before


def test_a_live_programmer_that_does_not_get_empty(console, check):
    console.after("^Store Sequence 9990 Cue 20", lambda: setattr(console.quirks, "clear_fails", True))
    code, text, _ = check("--live", "--auto", "--show", "tour_2026", "--stage")
    assert code == 1 and "FAIL  ma3_clear_programmer: MA3 said OK, but all 2 values that you set are still visible" in text
    assert console.sequence(9990).cues == []


@pytest.mark.parametrize("holds, said", [
    ("all", "ok    a tracking break: written into cue 11 by a store: {'1 Dimmer': 30, '1 Pan': 50}, by a delete: {'2 Dimmer': 30}"),
    ("store", "ok    a tracking break: written into cue 11 by a store: {'1 Dimmer': 30, '1 Pan': 50}, by a delete: nothing"),
    ("", "FAIL  a tracking break: MA3 did not write the old value of fixture 1 into cue 11, only {}"),
])
def test_a_tracking_break_that_a_person_sets(console, check, holds, said):
    """No command for it is known."""
    console.quirks.breaks_hold = holds
    before = rest_of_the_show(console)

    def answer(prompt):
        if "edit the cell Break of cue 11" in prompt:
            console.sequence(9990).cue(11).breaks = True
        return "tour_2026" if "Type the name" in prompt else ""

    code, text, report = check("--live", answer=answer)
    assert said in text and code == (0 if holds else 1), text
    assert report["facts"]["break"]["reads"] == "Yes"
    assert rest_of_the_show(console) == before and console.sequence(9990).cues == []
    code, text, _ = check("--live", "--show", "tour_2026", "--sequence", "9991", answer=lambda prompt: "s" if "cell Break" in prompt else "")
    assert code == 0 and "ok    a tracking break: not tried" in text


def test_a_text_that_nobody_has_seen(console, check, monkeypatch):
    """If a cue without a break reads like one, the tools would be wrong about every cue."""
    real = Cue._property
    monkeypatch.setattr(Cue, "_property", lambda self, name: ("Default", None) if name.lower() == "break" else real(self, name))
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "FAIL  ma3_program_cues: cue 4 is new, but the tools see a break in " in text
    assert report["facts"]["unset"]["Break"] == "Default" and console.sequence(9990).cues == []


def test_a_console_that_puts_preview_on_stage(console, check, monkeypatch):
    """The check has to see it, although everything is dark again when an answer arrives. Nothing is stored."""
    real = Show.stage

    def leaking(self):
        seen = {ui: v.level for u in self.users if u.profile.in_preview for ui, v in u.profile.preview.programmer.items()}
        return real(self) | seen

    monkeypatch.setattr(Show, "stage", leaking)
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "FAIL  values in Preview stay off the stage: the output changed at 1." in text
    assert "Let agents only read here" in text and not report["finished"]
    assert console.sequence(9990) is None and console.sent("^(Store|Copy|Delete)") == []
    assert console.agent.env.name == "Normal" and console.agent.previewed == {}


def unreadable(universe, percent):
    raise RuntimeError("no access")


def test_an_output_that_cannot_be_read(console, check):
    """Then somebody has to watch the stage."""
    console.lua.globals()["GetDMXUniverse"] = unreadable
    code, text, _ = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "nobody watches the stage" in text and console.sequence(9990) is None
    for reply, stored in (("n", False), ("y", True)):
        asked = []

        def answer(prompt):
            asked.append(prompt)
            return reply if "[y/n]" in prompt else "s" if "s = skip" in prompt else ""

        code, text, report = check("--live", "--show", "tour_2026", answer=answer)
        assert any("please watch fixtures 1 + 2 + 3 on stage now" in prompt for prompt in asked)
        assert code == 1 and (console.sequence(9990) is not None) == stored
        assert [r["check"] for r in report["results"] if not r["ok"]] == (
            ["DMX output"] if stored else ["DMX output", "values in Preview stay off the stage"])


def test_an_output_that_does_not_follow(console, check):
    """With the grand master down, all the checks of the output would say nothing."""
    console.lua.globals()["GetDMXUniverse"] = lambda universe, percent: console.table({})
    code, text, _ = check("--live", "--auto", "--show", "tour_2026", "--stage")
    assert code == 1 and "FAIL  this check can see the stage: the output did not change" in text
    assert console.agent.live == {}


def test_an_effect_that_runs_is_no_leak(console, check):
    """It moves all the time, also while something is in Preview."""
    real, count = console.lua.globals()["GetDMXUniverse"], itertools.count()

    def moving(universe, percent):
        levels = real(universe, percent)
        levels[500] = next(count) % 100
        return levels

    console.lua.globals()["GetDMXUniverse"] = moving
    code, text, _ = check("--live", "--auto", "--show", "tour_2026")
    assert code == 0, text
    assert "nothing changed on stage (1 addresses move by themselves and were left out)" in text


def test_an_undo_that_does_nothing(console, check, monkeypatch):
    """The script compares by itself, whatever the tool says."""
    monkeypatch.setattr(server, "ma3_undo_change", lambda change_id: "{}")
    code, text, _ = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "FAIL  change a value, then undo: after the undo this is different: stored values" in text


def load(console, name, theirs=True):
    """What it looks like when somebody loads another show: the plugin was ended, and there are other cues."""
    console.freeze()
    console.kill()
    console.step()
    console.socket._props["showfile"] = name
    for no in (50, 9900):
        if console.sequence(no):
            console.pool.Sequences._kids.remove(console.sequence(no))
    if theirs:
        console.add_sequence(50, "Theirs").add_cue(1, {(1, "Dimmer"): 33}, "Theirs")
    console.load_plugin()
    console.call()
    console.commands.clear()
    console.run()


@pytest.mark.parametrize("moment, theirs", [
    ("ma3_program_cues", True), ("ma3_program_cues", False), ("raw programmer data: our own values.", True), ("ma3_playback.", True),
])
def test_another_show_is_loaded_in_the_middle(console, check, moment, theirs):
    """Nothing may be done in that show, also not to clean up."""
    console.global_vars.data["MCP_MODE"] = "full"

    def answer(prompt):
        if f"Next: {moment}" in prompt or f"Next: {moment.rstrip('.')}." in prompt:
            load(console, "other_show", theirs)
        return "s" if "s = skip" in prompt else ""

    code, text, report = check("--live", "--stage", "--show", "tour_2026", "--sequence", "50", answer=answer)
    assert code == 1 and "STOPPED" in text and not report["finished"]
    assert 'The show "other_show" is open now instead of "tour_2026"' in text
    assert 'Look at sequence 50 in the show "tour_2026"' in text
    assert "deleted 0 cues" not in text
    assert [c.name for c in console.sequence(50).cues] == ["Theirs"] if theirs else console.sequence(50) is None
    assert console.sent("^(?!Clear)") == []


def test_the_show_is_saved_under_another_name_while_there_is_light(console, check):
    def answer(prompt):
        if "Next: raw programmer data: our own values." in prompt:
            console.socket._props["showfile"] = "tour_2026_b"
        return ""

    code, text, _ = check("--live", "--stage", "--show", "tour_2026", answer=answer)
    assert code == 1 and "ok    ma3_clear_programmer" in text
    assert console.agent.live == {}


@pytest.mark.parametrize("stop", ["raw programmer data: our own values.", "ma3_store_cue", "ma3_playback.", "the running cue is protected"])
def test_stopping_leaves_no_light_on_stage(console, check, stop):
    console.global_vars.data["MCP_MODE"] = "full"
    before = rest_of_the_show(console)
    gone = []

    def answer(prompt):
        """From then on nobody wants to go on with anything."""
        if gone or f"Next: {stop}" in prompt:
            gone.append(prompt)
        return "q" if gone else "s" if "s = skip" in prompt else ""

    code, text, report = check("--live", "--stage", "--show", "tour_2026", answer=answer)
    assert len(gone) == 1 and code == 1 and "THE CHECK DID NOT FINISH" in text and report["stopped"] == ["You stopped the check."]
    assert rest_of_the_show(console) == before
    assert console.sequence(9990).cues == []


def test_an_answer_that_nobody_expected(console, check, monkeypatch):
    """A mistake in the script itself must not keep it from cleaning up."""
    monkeypatch.setattr(server, "ma3_program_cues", lambda *_: "[]")
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and report["finished"]
    assert "FAIL  ma3_program_cues: TypeError: list indices" in text
    monkeypatch.setattr(test_endpoints.LiveCheck, "with_operator", lambda self: {}["nothing"])
    code, text, report = check("--live", "--operator", "--show", "tour_2026", "--sequence", "9991", answer=lambda prompt: "s")
    assert code == 1 and report["stopped"] == ["KeyError: 'nothing'"]
    assert console.sequence(9990).cues == console.sequence(9991).cues == []


def test_a_plugin_that_does_not_run(console, check, impatient):
    console.freeze()
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "FAIL  ma3_status: MA3 does not answer" in text
    assert not report["finished"]


def test_somebody_changes_the_output_meanwhile(console, check):
    console.after("^Store Sequence 9990 Cue 1 ", lambda: console.operator.cmd("Fixture 9 At 77"))
    code, text, _ = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1
    assert "FAIL  ma3_set_cue_values: the output changed at 1." in text


def test_you_can_stop(console, check):
    answers = iter(["", "", "", "tour_2026", "", "q"])
    code, text, _ = check("--live", answer=lambda prompt: next(answers))
    assert code == 1 and "You stopped the check" in text and "THE CHECK DID NOT FINISH" in text
    assert console.sequence(9990) is None


@pytest.mark.parametrize("quirk", [{}, {"leak": "under"}, {"leak": "over"}], ids=lambda q: q.get("leak", "plain"))
def test_with_a_person_at_the_other_station(console, check, quirk):
    """The fake operator does what the script asks for."""
    for name, value in quirk.items():
        setattr(console.quirks, name, value)
    asked = []

    def answer(prompt):
        asked.append(prompt)
        if "Type the name" in prompt:
            return "tour_2026"
        if '"status"' in prompt:
            return "y"
        if "s = skip" in prompt:
            return "s"
        if "[y/n]" in prompt:
            env = console.operator.profile.preview if "Preview still on" in prompt else console.operator.profile.normal
            level = 40 if "Preview still on" in prompt else 30
            return "y" if env.programmer[console.ui(1, "Dimmer")].level == level else "n"
        for command in prompt.split("\n")[1].removeprefix("AT THE OTHER STATION: ").split("then "):
            command = command.strip(" ,.").removesuffix(", and leave it in the programmer").removesuffix(", and stay in Preview")
            assert console.operator.cmd(command.split("   (or")[0]) == "OK"
        return ""

    code, text, report = check("--live", "--operator", answer=answer)
    assert code == 0, text
    assert len(asked) == 15
    assert "no false alarm; the cue reads 45 for the preset that went from 30 to 45" in text
    assert not console._find("Preset 1.9990")
    assert ("VISIBLE" in text) == bool(quirk)
    assert console.global_vars.data["MCP_MODE"] == "program"
    assert call(server.ma3_status)["mode"] == "program"
    assert console.operator.live == {} and console.operator.previewed == {}


def test_it_does_not_wait_for_a_person_who_is_not_there(check):
    with pytest.raises(SystemExit):
        check("--live", "--auto", "--operator")


def test_a_lost_connection_ends_the_check(console, check, impatient):
    console.after("^Store Sequence 9990 Cue 1 ", console.kill)
    code, text, report = check("--live", "--auto", "--show", "tour_2026")
    assert code == 1 and "the state of the console is not known" in text
    assert "The cleanup did not finish" in text and len(report["stopped"]) == 2
    assert "ran: unknown" in report["results"][-2]["problem"]


def test_problems_are_errors_of_the_script_and_not_of_the_tool():
    with pytest.raises(test_endpoints.Problem, match="should have been refused"):
        test_endpoints.refused("locked", lambda: "{}")

    def fails():
        raise MA3Error("no", code="changed")

    assert test_endpoints.refused("changed", fails) == "no"
    with pytest.raises(MA3Error):
        test_endpoints.refused("locked", fails)
