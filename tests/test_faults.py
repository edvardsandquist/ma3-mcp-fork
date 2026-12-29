"""
Each command of each tool goes wrong once: MA3 answers OK and does nothing, it refuses, or it ends the
plugin right after the command. The answer has to show it, and nothing may be left behind.
"""

import json
import re

import pytest
from area_fixtures import FAULTS as NO_OOPS  # Oops of MA3 cannot bring back what was changed in the patch
from areas import AREAS, collect
from conftest import build_show, call, error, state
from fake_ma3 import Console

from ma3_mcp import ma3_comm, server
from ma3_mcp.errors import MA3Error

LOOKS = [{"fixtures": "1", "values": {"Dimmer": 20}}, {"fixtures": "2", "presets": ["4.1"]}]


# ---- what happened before -------------------------------------------------------------


def edited(tool, *args, **options):
    """Returns the number of the change."""
    def edit(console):
        r = call(tool, *args, **options)
        return r.get("change_id") or r["cues"][0]["change_id"]
    return edit


def selected(spec):
    return lambda console: call(server.ma3_select, spec)


def live(console):
    call(server.ma3_select, "1 Thru 3")
    call(server.ma3_set_attribute, "Dimmer", 40)


def stored(console):
    live(console)
    call(server.ma3_store_cue, 30)


def interrupted(console):
    console.after("^Store", console.kill)
    error(server.ma3_set_cue_values, "1", {"Dimmer": 11}, 20)
    console.call()
    call(server.ma3_status)


def playing(console):
    console.global_vars.data["MCP_MODE"] = "full"
    call(server.ma3_goto_cue, 2)


def assigned(console):
    console.global_vars.data["MCP_MODE"] = "full"
    console.operator.cmd("Assign Sequence 5 At Page 1.201")


# ---- the tools ------------------------------------------------------------------------


def undo(change):
    return call(server.ma3_undo_change, change)


# name: (what happened before, the tool)
EDITS = {
    "preset into a new cue": (None, lambda _: call(server.ma3_apply_preset_to_cue, "4.1", "Group 1", 20)),
    "preset into a cue": (None, lambda _: call(server.ma3_apply_preset_to_cue, "4.2", "1 Thru 3", 2, override=True)),
    "values into a new cue": (None, lambda _: call(server.ma3_set_cue_values, "1", {"Dimmer": 40, "Pan": 20}, 20, name="A", fade_out=3)),
    "values into a cue": (None, lambda _: call(server.ma3_set_cue_values, "1", {"Dimmer": 40}, 3, mode="overwrite", override=True)),
    "cue only": (None, lambda _: call(server.ma3_set_cue_values, "1", {"Zoom": 40}, 2, cue_only=True, override=True)),
    "a new part": (None, lambda _: call(server.ma3_program_cues, [{"cue": 3, "part": 1, "name": "P", "looks": LOOKS, "override": True}])),
    "two cues": (None, lambda _: call(server.ma3_program_cues, [
        {"cue": 20, "looks": LOOKS}, {"cue": 21, "looks": LOOKS, "trigger_type": "Time", "trigger_time": 3}])),
    "times": (None, lambda _: call(server.ma3_set_cue_timing, 3, fade_in=4, delay_in=1, name="B", override=True)),
    "trigger": (None, lambda _: call(server.ma3_set_cue_trigger, 3, "Time", 5, override=True)),
    "delete": (None, lambda _: call(server.ma3_delete_cue, 3, override=True)),
    "undo of a change": (edited(server.ma3_set_cue_values, "1", {"Dimmer": 40}, 3, override=True), undo),
    "undo of cue only": (edited(server.ma3_set_cue_values, "1", {"Zoom": 40}, 2, cue_only=True, override=True), undo),
    "undo of a new cue": (edited(server.ma3_set_cue_values, "1", {"Dimmer": 40}, 20), undo),
    "undo of a new part": (edited(server.ma3_program_cues, [{"cue": 3, "part": 1, "looks": LOOKS, "override": True}]), undo),
    "undo of a delete": (edited(server.ma3_delete_cue, 2, override=True), undo),
    "undo of times": (edited(server.ma3_set_cue_timing, 2, fade_in=4, name="B", override=True), undo),
}

TOOLS = EDITS | {
    "recover": (interrupted, lambda _: call(server.ma3_recover)),
    "store": (live, lambda _: call(server.ma3_store_cue, 3, override=True)),
    "store a part": (live, lambda _: call(server.ma3_store_cue_part, 3, 1, "P", override=True)),
    "clear": (live, lambda _: call(server.ma3_clear_programmer)),
    "clear after a store": (stored, lambda _: call(server.ma3_clear_programmer)),
    "raw clear": (live, lambda _: call(server.ma3_command, "ClearAll")),
    "select": (selected("5"), lambda _: call(server.ma3_select, "Group 1 + Fixture 101 Thru 103")),
    "select nothing": (selected("5"), lambda _: call(server.ma3_select, "Clear")),
    "attribute": (selected("1 Thru 3"), lambda _: call(server.ma3_set_attribute, "Dimmer", 33)),
    "attribute of cells": (selected("201"), lambda _: call(server.ma3_set_attribute, "ColorRGB_R", 33)),
    "attribute of one fixture": (selected("1"), lambda _: call(server.ma3_set_attribute_single, 5, "Dimmer", 33)),
    "assign": (None, lambda _: call(server.ma3_assign_to_executor, "Sequence", 5, 1, 202, "Front")),
    "label": (assigned, lambda _: call(server.ma3_label_executor, 1, 201, "Front")),
    "go": (playing, lambda _: call(server.ma3_playback, "go", 1)),
    "off": (playing, lambda _: call(server.ma3_playback, "off", 1)),
    "goto": (playing, lambda _: call(server.ma3_goto_cue, 3)),
    "picture of a cue": (None, lambda _: json.loads(server.ma3_look(cue=2)[0])),
    "executor": (assigned, lambda _: call(server.ma3_executor_go, 1, 201)),
} | collect("FAULTS")


class Attempt:
    """
    Runs one tool on a console of its own.

    fault: "ignored", "refused" or "killed";  nth: the number of the command that it happens to, 0 for none
    """

    def __init__(self, folder, monkeypatch, name, fault, nth):
        folder.mkdir()
        monkeypatch.setenv("MA3_IPC_DIR", str(folder))
        connection = ma3_comm.Connection("test agent")
        monkeypatch.setattr(ma3_comm, "connection", connection)
        monkeypatch.setattr(server, "connection", connection)
        self.console = build_show(Console(folder))
        self.commands, self.counting = [], False
        lua = self.console.lua.globals()
        cmd, set_value = lua["Cmd"], lua["SetProgPhaser"]

        def fault_now(text):
            if self.counting:
                self.commands.append(text)
            return fault if self.counting and len(self.commands) == nth else ""

        def run(text, *more):
            now = fault_now(text)
            if now == "killed":
                self.console.kill()
            return {"ignored": "OK", "refused": "Not possible at the moment"}.get(now) or cmd(text, *more)

        lua["Cmd"] = run
        lua["SetProgPhaser"] = lambda ui, data: None if fault_now(f"SetProgPhaser {ui}") else set_value(ui, data)
        before, tool = TOOLS[name]
        self.console.call()
        self.console.run()
        given = before and before(self.console)
        self.known = self.changes()
        self.before, self.counting, earlier = self.look(), True, len(self.console.oops)
        self.answer = self.error = None
        try:
            # Without what is different every time
            self.answer = re.sub(r"\d{6}-\d{6}-\d+|\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", "", json.dumps(tool(given)))
        except MA3Error as e:
            self.error = e
        self.counting, self.after, self.sent = False, self.look(), self.console.oops[earlier:]

    def look(self):
        """Everything that a tool can change. The show comes first. Only the names of the backups are left out."""
        with self.console.lock:
            pool, agent = self.console.pool, self.console.agent
            cues = {s.no: (s.name, state(self.console, s.no), s.running, s.current and s.current.no)
                    for s in pool.Sequences._kids if s.no != 9900}
            executors = {(p.no, e.no): e.target.no for p in pool.Pages._kids for e in p._kids}
            pools = [(h.no, h.name) for pool in (agent.profile.Views, agent.profile.Cameras, self.console.images) for h in pool._kids]
            screen = self.console.screens[1].view["name"], self.console.flash._props["rgba"], pools
            return (cues, executors, agent.live, screen, [area.look(self.console) for area in AREAS]), agent.previewed, agent.env.name, list(agent.env.selection)

    @staticmethod
    def changes():
        return [change["id"] for change in call(server.ma3_get_change_log)["changes"]]


@pytest.fixture
def attempt(folder, impatient, monkeypatch):
    attempts = []

    def start(name, fault="", nth=0):
        if attempts:
            attempts[-1].console.freeze()
        attempts.append(Attempt(folder / str(len(attempts)), monkeypatch, name, fault, nth))
        return attempts[-1]

    yield start
    attempts[-1].console.freeze()


@pytest.mark.parametrize("fault", ["ignored", "refused"])
@pytest.mark.parametrize("name", TOOLS)
def test_a_command_does_nothing(attempt, name, fault):
    good = attempt(name)
    assert good.error is None and good.commands
    for nth, command in enumerate(good.commands, 1):
        bad = attempt(name, fault, nth)
        if bad.error:
            assert bad.error.ran == "yes" or bad.after[0] == bad.before[0], f"{command}: something was changed, but the error says {bad.error}"
        elif bad.after != good.after:
            assert bad.answer != good.answer, f"{command}: nobody noticed that it was {fault}"


@pytest.mark.parametrize("name", [*EDITS, "store", "store a part", "assign", "label", *(name for name in collect("FAULTS") if name not in NO_OOPS)])
def test_an_edit_is_one_step_for_oops(attempt, name):
    """Everything that changes the show has to be in the same undo group of MA3."""
    sent = attempt(name).sent
    groups = {group for group, command in sent if re.match("(Store|Set|Copy|Move|Clone|Delete|Label|Assign|Cook) ", command)}
    if not groups and [command for _, command in sent] == ["Oops /NoConfirmation"]:
        return  # an undo that is itself the Oops of MA3
    assert len(groups) == 1 and "" not in groups


# These send the same commands as others, and this test has to wait for a timeout each time.
SIMILAR = ("preset into a new cue", "preset into a cue", "values into a cue", "a new part")


@pytest.mark.parametrize("name", [name for name in EDITS if name not in SIMILAR])
def test_the_console_ends_the_plugin(attempt, name):
    """What is left in Preview can be cleared, and what was changed can be undone."""
    good, unclear = attempt(name), []
    for nth, command in enumerate(good.commands, 1):
        bad = attempt(name, "killed", nth)
        console = bad.console
        if bad.error is None:  # only the answer was missing
            assert bad.after == good.after, command
            continue
        assert bad.error.ran == "unknown", command
        console.wait(lambda: not console.calls)
        console.call()
        if "needs_recovery" in call(server.ma3_status):
            call(server.ma3_recover)
        assert (console.agent.previewed, console.agent.env.name) == ({}, "Normal"), command
        warnings = []
        for change in bad.changes():
            if change not in bad.known:
                warnings += call(server.ma3_undo_change, change, override=True).get("warnings", [])
        before, now = bad.before[0], bad.look()[0]
        if name in ("cue only", "undo of cue only") and now != before:
            # The one frame in which MA3 has changed cue 3 as well, and nothing about that is noted yet.
            assert "Please look at cue 3: it is not as it was before" in " ".join(warnings), command
            unclear.append(command)
            for cues, *_ in (before, now):
                cues[1][1].pop(3000)
        assert now == before, command
    assert len(unclear) <= 1
