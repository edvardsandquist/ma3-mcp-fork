#!/usr/bin/env python3
"""
Check the MCP server and its plugin on a real console.

The tests in tests/ use a stand-in for grandMA3. This script shows whether the real console
behaves like it. It writes to the console, so nothing happens without --live and without the
name of the open show file. Use it only when nobody needs the rig.

    python -m ma3_mcp.test_endpoints --live               step by step
    python -m ma3_mcp.test_endpoints --live --auto        without pauses
    python -m ma3_mcp.test_endpoints --live --operator    with a person at the other station

First it puts a dimmer into Preview and looks whether anything on stage follows. If so, it stops.
Then it works in a sequence of its own (--sequence), which must not exist yet, and deletes the
cues at the end. The output on stage must not change, which it checks by itself: where every
channel gets its value from, and the DMX levels. Only --stage also tries the tools that do
change the stage. With --operator it tells the person at the other station what to type: some
values, and a dimmer preset that is deleted again.

The results go to ma3_live_check.json. That file contains names from the show.
"""

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

from ma3_mcp import __version__, server
from ma3_mcp.errors import MA3Error
from ma3_mcp.ma3_comm import Connection

# After one of these errors the state of the console is not known, so the check ends.
SERIOUS = {"no_answer", "cleanup_failed", "needs_recovery", "left_preview", "wrong_user", "plugin_restarted", "old_plugin", "no_folder"}
PLUGIN = Path(__file__).resolve().parent.parent / "plugin" / "mcp_server.lua"
QUIT = ("q", "quit", "exit")


class Problem(Exception):
    """The console did something else than expected."""


class Stop(Exception):
    """The check cannot go on."""


def need(condition: Any, text: str) -> None:
    if not condition:
        raise Problem(text)


def patient(tool: Callable[..., str], *args: Any, **kwargs: Any) -> str:
    """
    Run a tool. The live programmer is reserved for one agent for two minutes, also after an earlier
    run of this check that was stopped. Wait until it is free.
    """
    for _ in range(9):
        try:
            return tool(*args, **kwargs)
        except MA3Error as error:
            if error.code != "busy" or not error.retry_safe:
                raise
            print("        another agent, or an earlier run of this check, still has the live programmer. Waiting for it ...")
            time.sleep(15)
    return tool(*args, **kwargs)


def run(tool: Callable[..., str], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run a tool and read its answer."""
    return json.loads(patient(tool, *args, **kwargs))


def refused(code: str, tool: Callable[..., str], *args: Any, **kwargs: Any) -> str:
    """Run a tool that has to stop with this error. Returns its message."""
    try:
        patient(tool, *args, **kwargs)
    except MA3Error as error:
        if error.code != code:
            raise
        return error.message
    raise Problem(f"this should have been refused ({code}), but it was done")


class LiveCheck:
    def __init__(self, options: argparse.Namespace):
        self.options = options
        self.sequence: int = options.sequence
        self.fixtures: list[int] = list(options.fixtures)
        self.mode = self.show = ""
        self.results: list[dict[str, Any]] = []
        self.facts: dict[str, Any] = {}  # raw data, to be looked at later
        self.universes: list[int] = []
        self.output: dict[str, Any] = {}  # what is on stage, and must stay as it is
        self.moving: set[str] = set()  # what of it changes by itself
        self.created = False

    @property
    def spec(self) -> str:
        """All fixtures of this check, as a selection."""
        return " + ".join(map(str, self.fixtures))

    # ---- talking to the person ------------------------------------------------------

    def ask(self, text: str) -> str:
        try:
            return input(f"\n{text}\n> ").strip()
        except EOFError:
            raise Stop("There is nobody to answer. Use --auto and --show.") from None

    def wait_for(self, text: str) -> str:
        """Like ask, but q ends the check."""
        answer = self.ask(text).lower()
        if answer in QUIT:
            raise Stop("You stopped the check.")
        return answer

    def please(self, text: str) -> None:
        self.wait_for(f"AT THE OTHER STATION: {text}\nPress Enter when it is done.")

    def confirm(self, text: str) -> None:
        need(self.wait_for(f"{text} [y/n]") in ("y", "yes", "j", "ja"), "the answer was no")

    def check(self, name: str, function: Callable[[], Any], always: bool = False) -> Any:
        """
        Run one check and write down what came out. Returns None when it failed.

        always: this cleans up, so nobody is asked, and the function looks itself which show is open
        """
        if not (always or self.options.auto or self.options.operator):
            self.wait_for(f"Next: {name}. Enter = run it, q = stop")
        entry: dict[str, Any] = {"check": name, "ok": False, "problem": "it was interrupted"}
        self.results.append(entry)
        stop = None
        try:
            if not always:
                self.same_show()
            entry["result"] = function()
            entry["ok"] = True
            del entry["problem"]
        except Stop as error:
            entry["problem"], stop = str(error), error
        except (MA3Error, Problem) as error:
            entry["problem"] = str(error)
            if isinstance(error, MA3Error) and error.code in SERIOUS:
                stop = Stop("After this error the state of the console is not known.")
        except Exception as error:  # An answer that this script did not expect. Go on, and clean up in the end.
            entry["problem"] = f"{type(error).__name__}: {error}"
        text = entry.get("problem") or (entry["result"] if isinstance(entry["result"], str) else "")
        print(f"  {'ok  ' if entry['ok'] else 'FAIL'}  {name}" + (f": {text}" if text else ""))
        if stop:
            raise stop
        return entry.get("result")

    def same_show(self) -> None:
        """Stop when another show is open now. The person only agreed to the first one."""
        if self.show:
            now = server.connection.request("hello").result.get("showfile")
            if now != self.show:
                raise Stop(f'The show "{now}" is open now instead of "{self.show}", so nothing more was changed.')

    def insist(self, tool: Callable[..., str], *args: Any) -> dict[str, Any]:
        """Run a tool that takes something off the stage. A plugin that was restarted refuses the first request."""
        try:
            return run(tool, *args)
        except MA3Error as error:
            if error.code != "plugin_restarted":
                raise
            return run(tool, *args)

    # ---- the output on stage ------------------------------------------------------------

    def read_output(self) -> dict[str, Any]:
        """Where each channel gets its output from, and the DMX levels as far as this station can read them."""
        answer = server.connection.request("output.read", {"universes": self.universes}).result
        need(answer["readable"], "the console does not tell where its output comes from, so this check would see nothing")
        return answer["output"]

    def watch_output(self) -> str:
        """Remember the output, and what of it moves without us (effects, running cues)."""
        self.output, self.moving = self.read_output(), set()
        for _ in range(4):
            time.sleep(0.25)
            self.moving |= self.changed(self.read_output())
        levels = sum(not isinstance(value, str) for value in self.output.values())
        return f"{len(self.output) - levels} channels have a value, {levels} DMX addresses are above 0, {len(self.moving)} of all these move by themselves"

    def changed(self, now: dict[str, Any]) -> set[str]:
        def differs(old: Any, new: Any) -> bool:
            if isinstance(old, str) or isinstance(new, str):
                return bool(old != new)
            return abs((new or 0) - (old or 0)) > 0.5
        before = self.output
        return {key for key in now.keys() | before.keys() if differs(before.get(key), now.get(key))} - self.moving

    def quiet(self, function: Callable[[], Any]) -> Callable[[], Any]:
        """The same function, but the output has to stay as it is."""
        def watched() -> Any:
            result = function()
            now = self.read_output()
            changed = sorted(self.changed(now))
            self.output = now
            need(not changed, f"the output changed: {', '.join(changed[:8])} ({len(changed)} in all). Was that somebody else?")
            return result
        return watched

    # ---- cues ---------------------------------------------------------------------------

    def rows(self, cue: float, part: int = 0) -> dict[tuple[Any, str], dict[str, Any]]:
        """{(fixture, attribute): row} as it is stored in the cue."""
        answer = server._call("cue.values", cue=round(cue * 1000), sequence=self.sequence)
        parts = [p for p in answer.result["parts"] if p["part"] == part]
        need(parts, f"cue {cue} has no part {part}")
        return {(row["fixture"], row["attribute"]): row for row in parts[0]["rows"]}

    def look(self, cue: float) -> dict[tuple[Any, str], Any]:
        """{(fixture, attribute): value} of everything that is in effect in the cue, also from earlier cues."""
        answer = server._call("cue.values", cue=round(cue * 1000), sequence=self.sequence, tracked=True).result
        rows = [*answer["tracked"], *(row for part in answer["parts"] for row in part["rows"])]
        return {(row["fixture"], row["attribute"]): row.get("value") for row in rows}

    def dimmers(self, cue: float) -> dict[Any, float]:
        return {fixture: row["value"] for (fixture, name), row in self.rows(cue).items() if name == "Dimmer"}

    def whole(self, cue: float) -> dict[str, Any]:
        """Everything about a cue, to compare it later."""
        contents = run(server.ma3_get_cue_contents, cue, self.sequence)
        return {**contents, "stored values": run(server.ma3_get_cue_values, cue, self.sequence)["parts"]}

    def exists(self) -> Optional[dict[str, Any]]:
        """The overview of the sequence, or None when there is no such sequence."""
        try:
            return run(server.ma3_get_sequence_overview, self.sequence)
        except MA3Error as error:
            if error.code != "not_found":
                raise
            return None

    def there_and_back(self, name: str, cue: float, edit: Callable[[], dict[str, Any]]) -> None:
        """Edit a cue, take the edit back with ma3_undo_change, and compare."""
        def both() -> str:
            before = self.whole(cue)
            change = edit()
            need(change.get("deleted") or self.whole(cue) != before, "the edit changed nothing")
            undone = run(server.ma3_undo_change, change.get("change_id") or change["cues"][0]["change_id"])
            after = self.whole(cue)
            different = [f"{key}: {before.get(key)} -> {after.get(key)}" for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
            need(not different, f"after the undo this is different: {'; '.join(different)}")
            need(not undone.get("warnings"), "; ".join(undone.get("warnings", [])))
            return "; ".join(["changed and put back", *change.get("warnings", [])])
        self.check(name, self.quiet(both))

    def cue_only(self, fixtures: str, values: dict[str, float], mode: str = "merge") -> Callable[[], str]:
        """Change cue 1 with Cue Only. Cue 2 has to look as before."""
        def edit() -> str:
            before, look = (self.whole(1), self.whole(2)), self.look(2)
            change = run(server.ma3_set_cue_values, fixtures, values, 1, self.sequence, mode=mode, cue_only=True)
            after, warnings = self.look(2), change.get("warnings", [])
            run(server.ma3_undo_change, change["cues"][0]["change_id"])
            need((self.whole(1), self.whole(2)) == before, "the undo did not put both cues back")
            # An attribute that is new in the sequence has to end in cue 2, which then gets its default value.
            different = [key for key in look.keys() | after.keys()
                         if look.get(key) != after.get(key) and (key in look or after[key] == values.get(key[1]))]
            need(bool(different) == any(w.startswith("cue_only ") for w in warnings), "the tool does not tell what became of cue 2")
            if not different:
                return "; ".join(["cue 2 looks as before", *warnings])
            need(mode == "overwrite", f"cue 2 looks different now: {', '.join(f'{f} {a}' for f, a in sorted(different, key=str)[:8])}")
            return f"MA3 does not keep the {len(different)} values that the overwrite took out, and the tool tells it"
        return self.quiet(edit)

    # ---- 1. connection and reading ----------------------------------------------------------

    def connect(self) -> None:
        print("\n== Connection")

        def status() -> str:
            r = run(server.ma3_status)
            if not r["connected"]:
                raise Stop(r["problem"])
            self.mode, self.facts["status"] = r["mode"], r
            here = re.search(r'^local VERSION = "([^"]+)"', PLUGIN.read_text(encoding="utf-8"), re.M) if PLUGIN.exists() else None
            need(not here or here[1] == r["version"], f"the console runs plugin {r['version']}, but this folder has {here and here[1]}. Install it first.")
            need(r.get("environment") == "Normal", f"the station is in {r.get('environment')}. Leave it first (Preview Off)")
            need(not r.get("needs_recovery"), f"{r.get('needs_recovery')}. Run ma3_recover first")
            return f"plugin {r['version']}, server {__version__}, mode {self.mode}"

        if self.check("ma3_status", status) is None:
            raise Stop("The console is not ready.")

        def whoami() -> str:
            r = self.facts["whoami"] = run(server.ma3_whoami)
            need(not r["unavailable"], f"cannot be read: {', '.join(r['unavailable'])}")
            need(not r["profile_shared_with"], "; ".join(r.get("warnings", [])))
            return f"user {r['user']}, profile {r['profile']}, station {r['station']}, session {r['session']}, show {r['showfile']}"

        self.check("ma3_whoami", whoami)

        def speed() -> str:
            times = self.facts["response_ms"] = sorted(run(server.ma3_status)["response_ms"] for _ in range(15))
            return f"{statistics.median(times):.0f} ms, slowest {times[-1]} ms"

        self.check("time for an answer", speed)

    def confirm_show(self) -> None:
        name = str(self.facts["status"].get("showfile") or "")
        given = self.options.show
        if given is None:
            given = self.ask(f'This writes to the show "{name}", as described with --help. Type the name of the show to go on.')
        if not name or given != name:
            raise Stop(f'The open show is "{name}", not "{given}". Nothing was changed.')
        self.show = name

    def read(self) -> None:
        print("\n== Reading")
        fixtures = (self.check("ma3_list_fixtures", lambda: run(server.ma3_list_fixtures)) or {}).get("fixtures", [])
        self.universes = sorted({int(p[1]) for f in fixtures if (p := re.match(r"(\d+)\.", str(f.get("patch"))))})
        for f in fixtures:
            if self.options.fixtures or len(self.fixtures) == 3:
                break
            if "fid" in f and any(a["name"] == "Dimmer" and "cells" not in a for a in run(server.ma3_list_attributes, f["fid"])["attributes"]):
                self.fixtures.append(f["fid"])
        if len(self.fixtures) < 2:
            raise Stop("This needs two fixtures with a dimmer. Name them, for example with --fixtures 1 2 3")
        print(f"        using fixtures {self.spec}")
        one = self.fixtures[0]
        tools: list[tuple[Callable[..., str], tuple]] = [
            (server.ma3_list_attributes, (one,)), (server.ma3_get_attribute, (one, "Dimmer")), (server.ma3_get_fixture_value, (one, "Dimmer")),
            (server.ma3_get_fixture_status, (one,)), (server.ma3_list_groups, ()), (server.ma3_list_presets, ()), (server.ma3_get_selection, ()),
            (server.ma3_list_programmer, ()), (server.ma3_list_programmer_detailed, ()), (server.ma3_get_change_log, ()),
            (server.ma3_check_command, ("nothing-1",)), (server.ma3_query, ("Page 1",)), (server.ma3_list_children, ("Page 1",)),
            (server.ma3_list_executors, (1,)),
        ]
        for tool, args in tools:
            self.check(tool.__name__, lambda: run(tool, *args))
        overview = self.check("ma3_get_sequence_overview", lambda: run(server.ma3_get_sequence_overview)) or {}
        if overview.get("cues"):
            sequence, cue = overview["sequence"], overview["cues"][0]["cue"]
            address = f"Sequence {sequence} Cue {cue}"
            tools = [
                (server.ma3_get_cue_contents, (cue, sequence)), (server.ma3_get_cue_values, (cue, sequence)),
                (server.ma3_get_sequence_status, (sequence,)), (server.ma3_get_current_cue, (sequence,)),
                (server.ma3_get_property, (address, "CueInFade")), (server.ma3_get_all_properties, (address,)),
                (server.ma3_get_all_properties, (f"Sequence {sequence}",)),
            ]
            for tool, args in tools:
                self.check(tool.__name__, lambda: run(tool, *args))
        self.raw("before")

    def raw(self, when: str) -> list[dict[str, Any]]:
        """Write down what the console says about every value it shows in the programmer."""
        found: list[dict[str, Any]] = []

        def read() -> str:
            r = server.connection.request("prog.raw").result
            self.facts.setdefault("programmer", {})[when] = r
            found.extend(r["rows"])
            return f"{r['count']} values are visible"

        self.check(f"raw programmer data: {when}", read)
        return found

    # ---- 2. programming without the stage -------------------------------------------------------

    def program(self) -> None:
        print(f"\n== Programming in sequence {self.sequence}, invisible on stage")
        if self.mode not in ("program", "full"):
            raise Stop(f'The mode is "{self.mode}". Set it with  SetGlobalVariable "MCP_MODE" "program"  and start this check again.')
        if self.exists():
            raise Stop(f"Sequence {self.sequence} exists already. Choose a free number with --sequence.")
        if self.check("the output", self.watch_output) is None:
            raise Stop("Without it nobody would notice when something changes on stage.")
        if self.check("values in Preview stay off the stage", self.try_preview) is None:
            raise Stop("Everything that edits cues relies on this. Let agents only read here until it is clear what happened "
                       '(SetGlobalVariable "MCP_MODE" "read").')
        sequence, first, second = self.sequence, self.fixtures[0], self.fixtures[1]

        def dry() -> str:
            r = run(server.ma3_set_cue_values, self.spec, {"Dimmer": 70}, 1, sequence, dry_run=True)
            need(r["cues"][0]["values"] >= len(self.fixtures), "it does not list the values")
            need(not self.exists(), "it created the sequence")
            return "lists the values and stores nothing"

        self.check("dry run", self.quiet(dry))

        def store() -> str:
            self.created = True
            r = run(server.ma3_set_cue_values, self.spec, {"Dimmer": 70}, 1, sequence, name="Check 1", fade_in=2.5)
            need(r["live_programmer"] == "unchanged", f"the live programmer is {r['live_programmer']}")
            need(self.dimmers(1) == {f: 70 for f in self.fixtures}, f"the cue holds {self.dimmers(1)}")
            contents = run(server.ma3_get_cue_contents, 1, sequence)
            need((contents["name"], contents["fade_in"]) == ("Check 1", 2.5), f"name and time are {contents['name']}, {contents['fade_in']}")
            return "; ".join([f"{len(self.rows(1))} values", *r.get("warnings", [])])

        if self.check("ma3_set_cue_values", self.quiet(store)) is None:
            raise Stop("Without this tool the rest makes no sense.")
        self.check("ma3_apply_preset_to_cue", self.quiet(self.store_preset))

        def several() -> str:
            r = run(server.ma3_program_cues, [
                {"cue": 3, "name": "Check 3", "fade_in": 1, "looks": [
                    {"fixtures": str(first), "values": {"Dimmer": 20}}, {"fixtures": str(second), "values": {"Dimmer": 40}}]},
                {"cue": 3, "part": 1, "name": "Slow", "fade_in": 65, "looks": [{"fixtures": str(self.fixtures[-1]), "values": {"Dimmer": 60}}]},
                {"cue": 4, "trigger_type": "Time", "trigger_time": 1.5, "looks": [{"fixtures": self.spec, "values": {"Dimmer": 0}}]},
            ], sequence)
            need(len(r["cues"]) == 3 and self.rows(3, 1), "not everything was stored")
            contents = run(server.ma3_get_cue_contents, 4, sequence)
            need((contents["trigger_type"], contents["trigger_time"]) == ("Time", 1.5), f"the trigger is {contents['trigger_type']}")
            self.facts["unset"] = {name: run(server.ma3_get_property, f"Sequence {sequence} Cue 4{part}", name).get("value")
                                   for name, part in (("Release", ""), ("Break", ""), ("Assert", ""), ("TrackingDistance", " Part 0"))}
            wrong = [key for key in ("release", "break", "assert", "tracking_distance") if key in contents]
            need(not wrong, f"cue 4 is new, but the tools see a {', '.join(wrong)} in {self.facts['unset']}")
            return "; ".join(["2 cues, one with 2 parts", *r.get("warnings", [])])

        self.check("ma3_program_cues", self.quiet(several))

        def values(cue: float, level: float, **more: Any) -> Callable[[], dict[str, Any]]:
            return lambda: run(server.ma3_set_cue_values, str(first), {"Dimmer": level}, cue, sequence, **more)

        self.there_and_back("change a value, then undo", 1, values(1, 35))
        self.there_and_back("replace all values, then undo", 1, values(1, 5, mode="overwrite"))
        self.there_and_back("change a cue with a preset, then undo", 2, values(2, 35))
        self.there_and_back("change a cue with two parts, then undo", 3, values(3, 99, part=1))
        self.there_and_back("change name and times, then undo", 1, lambda: run(
            server.ma3_set_cue_timing, 1, sequence, fade_in=0, fade_out=70, delay_in=1, delay_out=2, snap_delay=0.5, name="Grün 100%"))
        self.there_and_back("change the trigger, then undo", 4, lambda: run(server.ma3_set_cue_trigger, 4, "Follow", 3, sequence))
        self.there_and_back("delete a cue with a preset, then undo", 2, lambda: run(server.ma3_delete_cue, 2, sequence))
        self.there_and_back("delete a cue with two parts, then undo", 3, lambda: run(server.ma3_delete_cue, 3, sequence))

        self.check("cue only", self.cue_only(self.spec, {"Dimmer": 11}))
        self.check("cue only, replacing all values", self.cue_only(str(first), {"Dimmer": 12}, "overwrite"))

        def new_attribute() -> str:
            new = self.unused(first)
            if not new:
                return "not tried, because these fixtures have no other attributes. Name others with --fixtures"
            return f"{new}: {self.cue_only(str(first), {new: 37})()}"

        self.check("cue only, with an attribute that is new in the sequence", new_attribute)

        def other_client() -> str:
            run(server.ma3_get_cue_values, 1, sequence)
            somebody = Connection("live check, second client")
            somebody.request("cue.props", {"cue": 1000, "sequence": sequence, "name": "Changed", "override": True}, changes=True)
            return refused("changed", server.ma3_set_cue_values, self.spec, {"Dimmer": 50}, 1, sequence)

        self.check("an edit stops when somebody changed the cue", self.quiet(other_client))
        if self.mode == "program":
            self.check("playback is locked", lambda: refused("locked", server.ma3_goto_cue, 1, sequence))
            print('        Release, tracking distance and tracking breaks were not tried. That needs  SetGlobalVariable "MCP_MODE" "full"')
        else:
            self.check("Release and tracking distance", self.quiet(self.flags))
            self.there_and_back("delete a cue with a tracking distance, then undo", 2, lambda: run(server.ma3_delete_cue, 2, sequence))
            self.there_and_back("delete a cue with Release, then undo", 3, lambda: run(server.ma3_delete_cue, 3, sequence))
            self.check("a tracking break", self.quiet(self.tracking_break))
        self.raw("after programming")

    def command(self, text: str) -> None:
        """A raw command, only in mode full."""
        server.connection.request("cmd", {"command": text}, changes=True)

    def unused(self, fixture: int) -> str:
        """An attribute of this fixture that no cue up to cue 4 has a value for, or nothing."""
        used = {name for _, name in self.look(4)}
        names = [a["name"] for a in run(server.ma3_list_attributes, fixture)["attributes"] if "cells" not in a and a["name"] not in used]
        return next((name for name in ("Pan", "Tilt", "Zoom") if name in names), names[0] if names else "")

    def flags(self) -> str:
        """These two say how far values track. The plugin has to understand what the console writes for them."""
        sequence, texts = f"Sequence {self.sequence}", {}
        self.facts["flags"] = texts

        def tracked(cue: float) -> set[tuple[Any, str]]:
            answer = server._call("cue.values", cue=round(cue * 1000), sequence=self.sequence, tracked=True).result
            return {(row["fixture"], row["attribute"]) for row in answer["tracked"]}

        def put(address: str, name: str, value: str) -> None:
            self.command(f'Set {address} Property "{name}" "{value}"')
            texts[name] = run(server.ma3_get_property, address, name).get("value")

        colors = tracked(4)
        need(colors and colors <= tracked(3), "nothing tracks from cue 2 into cue 4, so this cannot be tried. It needs a preset that fits (--preset)")
        put(f"{sequence} Cue 2 Part 0", "TrackingDistance", "3")
        need(colors <= tracked(3) and not tracked(4), f"the console writes {texts}, but the tools do not see that cue 2 tracks up to cue 3 only")
        put(f"{sequence} Cue 3", "Release", "Yes")
        need(not tracked(3), f"the console writes {texts}, but the tools do not see that nothing tracks into cue 3")
        return f"understood: {texts}"

    def tracking_break(self) -> str:
        """MA3 writes the old values into a cue with a tracking break when something in front of it changes."""
        if len(self.fixtures) < 3:
            return "not tried, it needs three fixtures"
        first, second, third = self.fixtures[:3]
        run(server.ma3_program_cues, [
            {"cue": 10, "looks": [{"fixtures": f"{first} + {second}", "values": {"Dimmer": 30}}]},
            {"cue": 11, "looks": [{"fixtures": str(third), "values": {"Dimmer": 30}}]}], self.sequence)
        self.command(f"Assign World 1 At Sequence {self.sequence} Cue 11 /NC")  # the world with everything in it
        facts = self.facts["break"] = {"reads": run(server.ma3_get_property, f"Sequence {self.sequence} Cue 11", "Break").get("value")}
        need("break" in run(server.ma3_get_cue_contents, 11, self.sequence), f'it reads "{facts["reads"]}", which the tools do not take for a break')

        def written(edit: Callable[[], dict[str, Any]]) -> dict[str, float]:
            """What MA3 writes into cue 11 because of this edit of cue 10. The undo has to take that out again."""
            before, change = self.rows(11), edit()
            new = {f"{fixture} {name}": row.get("value") for (fixture, name), row in self.rows(11).items() if (fixture, name) not in before}
            told = sum(kept["values"] for kept in change.get("kept_by_break", []))
            run(server.ma3_undo_change, change["change_id"])
            need(told == len(new), f"MA3 wrote {new} into cue 11, but the tool tells {told} values")
            need(self.rows(11) == before, "the undo did not put cue 11 back")
            return new

        facts["store"] = written(lambda: run(server.ma3_set_cue_values, str(first), {"Dimmer": 60}, 10, self.sequence)["cues"][0])
        facts["delete"] = written(lambda: run(server.ma3_delete_cue, 10, self.sequence))
        need(facts["store"] == {f"{first} Dimmer": 30}, f"MA3 wrote {facts['store']} into cue 11 instead of the old value of fixture {first}")
        return f"written into cue 11 by a store: {facts['store']}, by a delete: {facts['delete']}, and both taken out again"

    def try_preview(self) -> str:
        """The plugin looks at the output while the values are in Preview. Before and after would not show a flash."""
        changed: set[str] = set()
        for level in (100, 0):  # One of them is not what is on stage now.
            r = server.connection.request("preview.probe", changes=True, args={"fixtures": self.spec, "level": level, "universes": self.universes, "seconds": 1}).result
            changed.update(r["changed_inside"], r["changed_after"])
        need(not changed, f"the output changed: {', '.join(sorted(changed)[:8])} ({len(changed)} in all). If somebody else did that, start the check again")
        return f"nothing changed on stage ({r['moving']} outputs move by themselves and were left out)"

    def store_preset(self) -> str:
        presets = [self.options.preset] if self.options.preset else [p["preset"] for p in run(server.ma3_list_presets)["presets"]]
        # Colors first, because they change nothing else.
        for preset in sorted(presets, key=lambda p: not p.startswith("4."))[:20]:
            try:
                r = run(server.ma3_apply_preset_to_cue, preset, self.spec, 2, self.sequence)
            except MA3Error as error:
                if error.code == "nothing_applied" and not self.options.preset:
                    continue
                raise
            links = {str(row.get("preset", "none")).split(" ")[0] for row in self.rows(2).values()}
            need(links == {preset}, f"the values are linked to {', '.join(sorted(links))} instead of preset {preset}")
            return "; ".join([f"preset {preset}, {r['cues'][0]['values']} values, all linked", *r.get("warnings", [])])
        raise Problem("none of the presets fits these fixtures. Name one with --preset")

    # ---- 3. two people ------------------------------------------------------------------------------

    def with_operator(self) -> None:
        print("\n== With a person at the other station")
        print("   Somebody has to sit there now, logged in as the user who programs the show.")
        try:
            self.together()
        except BaseException:
            print(f"\nAT THE OTHER STATION: ClearAll, Preview Off, ClearAll, and delete the preset 1.{self.sequence} if you stored it.")
            raise

    def together(self) -> None:
        one, sequence = self.fixtures[0], self.sequence
        self.check("the plugin at the other station", lambda: self.confirm(
            'Type  Plugin "MCP Server" "status"  at the other station. Does it say that it is not running on this station?'))
        self.please(f"Fixture {one} At 30, and leave it in the programmer.")
        self.check("the output", self.watch_output)
        self.check("ma3_clear_programmer", self.quiet(lambda: run(server.ma3_clear_programmer)))
        self.raw("the other user has a value")

        def theirs() -> str:
            values = run(server.ma3_list_programmer_detailed)["values"]
            row = next((v for v in values if v.get("fixtures") == str(one)), {})
            need(row.get("owner") == "not ours", f"it is listed as {row or 'nothing'}")
            return f"it belongs to {row['user']}"

        self.check("whose value it is", theirs)
        self.check("a live tool leaves it alone", self.quiet(lambda: refused("in_use", server.ma3_set_attribute_single, one, "Dimmer", 50)))

        def edit(cue: float, fixtures: list[int]) -> Callable[[], str]:
            def store() -> str:
                r = run(server.ma3_set_cue_values, " + ".join(map(str, fixtures)), {"Dimmer": 66}, cue, sequence)
                need(self.dimmers(cue) == {f: 66 for f in fixtures}, f"the cue holds {self.dimmers(cue)}")
                return "; ".join(r.get("warnings", [])) or "stored"
            return store

        self.check("edit while the other user has a value", self.quiet(edit(30, self.fixtures)))
        self.check("the programmer of the other user", lambda: self.confirm(
            f"Is fixture {one} still at 30 in that programmer, and did nothing change on stage?"))
        self.please(f"Preview On, then Fixture {one} At 40, and stay in Preview.")
        self.raw("the other user is in Preview")
        # MA3 keeps one value per channel, also in Preview. An edit of the same one would take theirs away.
        self.check("edit the same fixture while the other user is in Preview", self.quiet(
            lambda: refused("preview_in_use", server.ma3_set_cue_values, str(one), {"Dimmer": 66}, 31, sequence)))
        self.check("edit another fixture while the other user is in Preview", self.quiet(edit(31, self.fixtures[1:])))
        self.check("the Preview of the other user", lambda: self.confirm(f"Is Preview still on there, with fixture {one} at 40?"))
        self.please("ClearAll, then Preview Off, then ClearAll.")
        self.check("the output", self.watch_output)

        def changed() -> str:
            run(server.ma3_get_cue_values, 30, sequence)
            self.please(f"Fixture {one} At 25, then Store Sequence {sequence} Cue 30 /Merge /NoConfirmation, then ClearAll.")
            return refused("changed", server.ma3_set_cue_values, self.spec, {"Dimmer": 50}, 30, sequence)

        self.check("a cue that the other user changed", changed)

        def updated() -> str:
            preset = f"1.{sequence}"
            need(all(p["preset"] != preset for p in run(server.ma3_list_presets, "1")["presets"]), f"preset {preset} exists already")
            self.please(f"Fixture {one} At 30, then Store Preset {preset} /NoConfirmation, then ClearAll.")
            try:
                run(server.ma3_apply_preset_to_cue, preset, str(one), 32, sequence)
                self.please(f"Fixture {one} At 45, then Store Preset {preset} /Merge /NoConfirmation, then ClearAll.")
                run(server.ma3_set_cue_values, str(self.fixtures[1]), {"Dimmer": 10}, 32, sequence)
                row = self.rows(32)[(one, "Dimmer")]
                need(str(row.get("preset", "")).split(" ")[0] == preset, "the link to the preset is gone")
                return f"no false alarm; the cue reads {row['value']:g} for the preset that went from 30 to 45"
            finally:
                self.please(f"Delete Preset {preset} /NoConfirmation.")

        self.check("a preset that the other user updated", updated)
        self.please(f"ClearAll, then Store Sequence {sequence} Cue 33 /NoConfirmation.")
        self.there_and_back("fill an empty cue, then undo", 33, lambda: run(server.ma3_set_cue_values, str(one), {"Dimmer": 50}, 33, sequence))

        def stop_button() -> str:
            self.please('SetGlobalVariable "MCP_MODE" "read"   (or the macro "MCP read only")')
            try:
                return refused("locked", server.ma3_set_cue_values, self.spec, {"Dimmer": 50}, 31, sequence, override=True)
            finally:
                self.please(f'SetGlobalVariable "MCP_MODE" "{self.mode}"')
                need(run(server.ma3_status)["mode"] == self.mode, "the mode was not set back")

        self.check("the stop button on the other station", stop_button)

    # ---- 4. tools that change the stage -----------------------------------------------------------------

    def on_stage(self) -> None:
        print("\n== Tools that change the stage")
        one, two = self.fixtures[:2]
        if not self.options.auto:
            self.wait_for(f"Fixtures {one} and {two} will light up now. Press Enter when that is all right, q = stop")
        self.check("the output", self.watch_output)

        def live() -> str:
            run(server.ma3_select, str(one))
            need(run(server.ma3_set_attribute, "Dimmer", 20)["fixtures_set"] == 1, "not exactly one fixture was set")
            # There is a value in the programmer now, so this must add to the selection and not replace it.
            need(run(server.ma3_select, f"{one} + {two}")["count"] == 2, "not both fixtures are selected")
            run(server.ma3_set_attribute, "Dimmer", 25)
            values = run(server.ma3_list_programmer_detailed)["values"]
            need(all(v.get("owner") == "ours" for v in values), f"not everything is called ours: {values}")
            return "selected, set and listed"

        def visible() -> str:
            changed = self.changed(self.read_output())
            need(changed, "the output did not change, so this check could not have seen anything on stage before either. Is the grand master down?")
            return f"it can: {len(changed)} outputs changed"

        def store() -> str:
            r = run(server.ma3_store_cue, 20, "Live", self.sequence)
            need(self.dimmers(20) == {one: 25, two: 25}, f"the cue holds {self.dimmers(20)}")
            return f"{r['values']} values"

        def clear() -> str:
            r = self.insist(server.ma3_clear_programmer)
            time.sleep(1)  # The console may fade.
            need(r["cleared"] is True, "; ".join(r.get("warnings", [])))
            return "the output is as before"

        try:
            self.check("ma3_select and ma3_set_attribute", live)
            self.check("this check can see the stage", visible)
            self.raw("our own values")
            self.check("ma3_store_cue", store)
            self.raw("our own values after the store")
            self.check("a second store is refused", lambda: refused("programmer_empty", server.ma3_store_cue, 21, "", self.sequence))
        finally:
            self.check("ma3_clear_programmer", self.quiet(clear), always=True)
        if self.mode != "full":
            print('        Playback was not tried. It needs  SetGlobalVariable "MCP_MODE" "full"')
            return

        def play(tool: Callable[..., str], argument: Any) -> Callable[[], str]:
            def start() -> str:
                r = run(tool, argument, self.sequence)
                need(r["is_playing"], "the sequence does not run")
                return f"in cue {r.get('current_cue')}"
            return start

        def running() -> str:
            cue = run(server.ma3_get_current_cue, self.sequence)["current_cue"]
            return refused("would_change_stage", server.ma3_set_cue_values, str(one), {"Dimmer": 1}, cue, self.sequence, override=True)

        def off() -> str:
            self.same_show()
            self.insist(server.ma3_playback, "off", self.sequence)
            time.sleep(1)
            return "the output is as before"

        try:
            self.check("ma3_goto_cue", play(server.ma3_goto_cue, 1))
            self.check("ma3_playback", play(server.ma3_playback, "go"))
            self.check("the running cue is protected", running)
        finally:
            self.check("ma3_playback off", self.quiet(off), always=True)

    # ---- the end --------------------------------------------------------------------------------------------

    def clean_up(self) -> None:
        if not self.created:
            return
        print("\n== Cleaning up")

        def delete() -> str:
            self.same_show()
            cues = [c["cue"] for c in (self.exists() or {"cues": []})["cues"]]
            for cue in cues:
                self.same_show()
                run(server.ma3_delete_cue, cue, self.sequence, override=True, backup=False)
            return f"deleted {len(cues)} cues"

        if self.check(f"empty sequence {self.sequence}", delete, always=True) is None:
            raise Stop("not all cues were deleted")
        backups = run(server.ma3_status).get("backup_sequence")
        print(f"\nLeft for you at the console: Delete Sequence {self.sequence}")
        if backups:
            print(f'The newest cues in sequence {backups} ("MCP Backup") are copies that this check made.')

    def report(self, stopped: list[str]) -> bool:
        failed = [r for r in self.results if not r["ok"]]
        path = Path(self.options.report)
        everything = {"server": __version__, "finished": not stopped, "stopped": stopped, "results": self.results, "facts": self.facts}
        path.write_text(json.dumps(everything, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"\n{len(self.results) - len(failed)} of {len(self.results)} checks are ok"
              + (", but THE CHECK DID NOT FINISH" if stopped else "") + f". Everything is in {path.resolve()}")
        for r in failed:
            print(f"  FAIL  {r['check']}: {r['problem']}")
        return not failed and not stopped

    def all(self) -> bool:
        """Run everything that was asked for. Returns whether all of it worked."""
        stopped = []

        def why(error: BaseException) -> str:
            known = {KeyboardInterrupt: "You stopped the check.", Stop: str(error), Problem: str(error), MA3Error: str(error)}
            return known.get(type(error), f"{type(error).__name__}: {error}")

        try:
            self.connect()
            self.confirm_show()
            self.read()
            self.program()
            if self.options.operator:
                self.with_operator()
            if self.options.stage:
                self.on_stage()
        except (Exception, KeyboardInterrupt) as error:
            stopped.append(why(error))
            print(f"\nSTOPPED: {stopped[-1]}")
        try:
            self.clean_up()
        except (Exception, KeyboardInterrupt) as error:
            stopped.append(f"The cleanup did not finish: {why(error)}")
            print(f"\n{stopped[-1]}\nLook at sequence {self.sequence} in the show \"{self.show}\" at the console.")
        return self.report(stopped)


def main(arguments: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="really talk to the console")
    parser.add_argument("--show", help="name of the open show file; asked for when left out")
    parser.add_argument("--auto", action="store_true", help="do not wait between the checks")
    parser.add_argument("--operator", action="store_true", help="also check what happens while somebody programs at another station")
    parser.add_argument("--stage", action="store_true", help="also try the tools that change the stage, and playback in mode full")
    parser.add_argument("--sequence", type=int, default=9990, help="free sequence number to work in (default 9990)")
    parser.add_argument("--fixtures", type=int, nargs="+", default=[], help="fixture IDs with a dimmer (default: the first three)")
    parser.add_argument("--preset", default="", help="preset that fits these fixtures, for example 4.1 (default: the first that fits)")
    parser.add_argument("--report", default="ma3_live_check.json", help="file for the results")
    options = parser.parse_args(arguments)
    if not options.live:
        parser.print_help()
        print("\nNothing was done. Add --live when nobody needs the rig.")
        return 2
    if options.auto and options.operator:
        parser.error("--operator needs a person who answers, so it does not go with --auto")
    return 0 if LiveCheck(options).all() else 1


if __name__ == "__main__":
    sys.exit(main())
