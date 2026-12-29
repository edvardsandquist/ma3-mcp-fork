"""MCP Server for grandMA3 control."""

import functools
import math
import re
from inspect import cleandoc, signature
from typing import Any, Callable, Literal, Optional, Union

import anyio
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ma3_mcp import __version__, pictures
from ma3_mcp.config import get_command_file, get_user
from ma3_mcp.errors import MA3Error
from ma3_mcp.ma3_comm import Answer, connection
from ma3_mcp.render import clean, group_rows, number, to_json


class StrictMCP(FastMCP):
    """
    FastMCP drops arguments that a tool does not have. With a misspelled dry_run a cue would
    really be deleted, so here such a call fails before anything is sent to the console.
    """

    def __init__(self, *args: Any, **kwargs: Any):
        self.arguments: dict[str, list[str]] = {}  # of each tool
        super().__init__(*args, **kwargs)

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for t in tools:
            t.inputSchema = {**t.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        known = self.arguments.get(name, list(arguments))
        unknown = [argument for argument in arguments if argument not in known]
        try:
            if not unknown:
                return await super().call_tool(name, arguments)
            problem = f"{name} has no argument {' or '.join(unknown)}. Its arguments: {', '.join(known) or 'none'}."
        except ToolError as error:
            if not isinstance(error.__cause__, ValidationError):
                raise
            wrong = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.__cause__.errors()]
            problem = f"Wrong arguments for {name}. {'; '.join(wrong)}."
        raise ToolError(str(MA3Error(f"{problem} Nothing was run.", code="bad_argument")))


mcp = StrictMCP(
    "grandMA3",
    # Some clients cut everything after 2,048 characters.
    instructions=cleandoc("""
    Control a grandMA3 lighting console in a show that a person, "the operator", is programming
    at the same time from another station. You have your own programmer. Everything else (stage,
    cues, presets, groups, patch) is shared.

    RULES
    1. Change cues with ma3_apply_preset_to_cue, ma3_set_cue_values, ma3_program_cues or
       ma3_set_recipe (effects). They work in Preview: the stage does not change, and the stored
       cue is checked. Prefer presets to raw values: then the cue follows its preset.
    2. Leave the live programmer alone (ma3_select, ma3_set_attribute, ma3_set_color,
       ma3_set_position, ma3_store_cue) unless the operator wants to see something on stage.
       Then always end with ma3_clear_programmer, also after an error.
    3. Read a cue before you change it (ma3_get_cue_values). If a tool says that it changed
       since then, the operator is probably working on it: read it again. Pass override=True or
       allow_live=True only when the operator agrees.
    4. Cues follow changed presets and groups. Patch, clone, add or delete only what was asked
       for, with dry_run=True first, and show the operator the result.
    5. When something is locked, say what you need. Look for no other way.
    6. Errors say whether something was changed ("ran"). After "ran: unknown" call
       ma3_check_command first. Never blindly repeat a command.

    USUAL STEPS
    ma3_status -> ma3_get_sequence_overview -> ma3_get_cue_values -> a tool from rule 1 (large
    edits: dry_run=True first) -> ma3_look (movement: ma3_record) -> tell the operator what
    changed. ma3_undo_change takes a change back.

    NOTATION
    - Fixtures: "1", "1 Thru 10 + 15", "Group 5 + Group 7". Use +, not a comma.
    - Presets: "4.1" is preset 1 in pool 4. Values are percent, times are seconds.
    - sequence=0 is the one selected on this station.
    - Cues track: a value stays until a later cue changes it. "tracks_into" lists the cues that
      also look different after an edit. cue_only=True keeps them as they are.
    """),
)


# =============================================================================
# Helpers
# =============================================================================


def _client_name() -> Optional[str]:
    """Name that the MCP client gave itself, for the change log."""
    try:
        params = mcp.get_context().session.client_params
        return params.clientInfo.name if params else None
    except (AttributeError, LookupError, ValueError):
        return None


def tool(*, changes: bool = False, destructive: bool = False, pictures: bool = False) -> Callable:
    """
    Register a tool. It runs in a thread, so that waiting for the console does not block the
    server. The plain function stays usable from Python.

    pictures: it returns a list of a text and pictures, not only a text
    """

    def register(function: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(function)
        async def run(*args: Any, **kwargs: Any) -> Any:
            connection.name = connection.name or _client_name()
            return await anyio.to_thread.run_sync(functools.partial(function, *args, **kwargs))

        hints = ToolAnnotations(readOnlyHint=not changes, destructiveHint=destructive, openWorldHint=False)
        mcp.add_tool(run, annotations=hints, structured_output=False if pictures else None)
        mcp.arguments[function.__name__] = list(signature(function).parameters)
        return function

    return register


def _learn(result: Any, sequence: Optional[int] = None) -> None:
    """Remember what the cues in an answer looked like, to notice later that somebody changed them."""
    if isinstance(result, list):
        for item in result:
            _learn(item, sequence)
    if not isinstance(result, dict):
        return
    sequence = result.get("sequence", sequence)
    if sequence and "k" in result:
        connection.remember(sequence, result["k"], result.get("print"))
    for key in ("cues", "prints", "next_cue", "kept_by_break", "taken_back"):
        _learn(result.get(key), sequence)


def _call(op: str, changes: bool = False, **args: Any) -> Answer:
    """Run an operation of the plugin and keep the fingerprints of the cues it returns."""
    try:
        answer = connection.request(op, {k: v for k, v in args.items() if v is not None}, changes=changes)
    except MA3Error as error:
        _learn(error.result)
        result = clean(error.result)
        # A cue that does not exist comes without any content: it only has to be forgotten.
        error.result = None if isinstance(result, dict) and result.keys() == {"sequence"} else result
        raise
    _learn(answer.result)
    return answer


def _show(answer: Answer, **more: Any) -> str:
    out = {**clean(answer.result), **{key: value for key, value in more.items() if value is not None}}
    if answer.warnings:
        out["warnings"] = answer.warnings
    return to_json(out)


def _thousandths(cue: float) -> int:
    """Cue 1.5 is 1500 inside the console."""
    k = round(cue * 1000)
    if k < 1 or abs(cue * 1000 - k) > 1e-6:
        raise MA3Error(f"{cue} is not a cue number. Use a number above 0 with at most three decimals.", code="bad_argument")
    return k


def _timing(fade_in: Optional[float] = None, fade_out: Optional[float] = None, delay_in: Optional[float] = None,
            delay_out: Optional[float] = None, snap_delay: Optional[float] = None) -> dict[str, float]:
    times = {"fade_in": fade_in, "fade_out": fade_out, "delay_in": delay_in, "delay_out": delay_out, "snap_delay": snap_delay}
    return {name: value for name, value in times.items() if value is not None}


def _timed(trigger_type: Optional[str]) -> bool:
    """Whether a trigger of this type has a time."""
    return (trigger_type or "").strip().lower() in ("time", "follow")


# =============================================================================
# Status
# =============================================================================

_MODES = {
    "off": "agents are switched off; only ma3_clear_programmer works",
    "read": "you can read, and clear your own programmer; changes and playback are locked",
    "program": "you can read and program; playback, faders and raw commands are locked",
    "full": "you can do everything, including playback",
}


@tool()
def ma3_status() -> str:
    """
    Is the console there, and what are you allowed to do?

    Returns whether MA3 answers and how fast, the mode the operator has set, the user and
    station you work as, the show file, whether this station is in Preview, whether an
    interrupted edit needs ma3_recover, who is using the live programmer, and the last change.
    """
    facts = {"server_version": __version__, "folder": str(get_command_file().parent)}
    try:
        answer = _call("status")
    except MA3Error as error:
        return to_json({"connected": False, "problem": str(error), **facts})
    mode = answer.result.get("mode", "")
    return _show(answer, connected=True, response_ms=round(answer.seconds * 1000), allowed=_MODES.get(mode, mode), **facts)


@tool()
def ma3_whoami() -> str:
    """
    Which user, profile, station and session do your commands run as?

    Also lists the users of the show and who shares your profile. Preview belongs to the
    profile, so nobody else should share yours.
    """
    answer = _call("whoami")
    shared = ", ".join(map(str, answer.result.get("profile_shared_with") or []))
    if shared and not any(shared in warning for warning in answer.warnings):
        answer.warnings.append(
            f"You share a user profile with {shared}, and with it the programmer and Preview. That is fine as long as nobody "
            "works as them at another station.")
    note = None if get_user() else (
        "The setting MA3_USER is empty, so your commands run as whoever starts the plugin. With the name of your user "
        "in it, nothing is run when the plugin was started at the wrong station.")
    return _show(answer, note=note)


@tool()
def ma3_check_command(request_id: str) -> str:
    """
    Find out what became of a command after an error with "ran: unknown".

    Args:
        request_id: The request_id from the error message
    """
    answer = _call("request.status", id=request_id)
    found = answer.result
    if found.pop("forgotten", None):
        return _show(answer, note="That was so long ago that the plugin has no record of it any more. Look at ma3_get_change_log and at the cue.")
    if not found.get("found"):
        return _show(answer, note=(
            f"There is no record of this command, so it has not run, or it only read something. The records go back to "
            f"{found.get('records_since')}. If you sent it before that, look at ma3_get_change_log and at the cue."))
    reply = found.pop("reply", None) or {}
    if found.get("state") == "interrupted":
        return _show(answer, note=(
            "The plugin was stopped or restarted in the middle of it, so it can be half done. Look at ma3_get_change_log and at the "
            "cue, and ask ma3_status whether ma3_recover is needed."))
    if found.get("state") != "done":
        return _show(answer, note="It is still running.")
    _learn(reply.get("result"))
    error, dry_run = reply.get("error") or {}, found.get("dry_run")
    return _show(answer, succeeded=bool(reply.get("ok")), ran=error.get("ran", "no" if dry_run else "yes"), message=error.get("message"),
                 change_id=error.get("change_id"), result=clean(reply.get("result")), reply_warnings=reply.get("warnings"),
                 note="This was a dry run, so nothing was changed." if dry_run else None)


# =============================================================================
# Programming cues without touching the stage
# =============================================================================


class Look(BaseModel):
    """What one selection of fixtures does in a cue."""

    model_config = ConfigDict(extra="forbid")

    fixtures: str = Field(description='For example "1 Thru 10 + 15" or "Group 5"')
    presets: list[str] = Field(default=[], description='Presets to use, for example ["4.1", "2.3"]')
    values: dict[str, float] = Field(default={}, description='Attribute values in percent, for example {"Dimmer": 80}')


class CueEdit(BaseModel):
    """One cue (or one part of it) to build."""

    model_config = ConfigDict(extra="forbid")

    cue: float
    looks: list[Look]
    part: int = 0
    name: str = ""
    mode: Literal["merge", "overwrite"] = Field(default="merge", description="For a cue that exists already")
    cue_only: bool = Field(default=False, description="Keep the following cues as they are")
    fade_in: Optional[float] = None
    fade_out: Optional[float] = None
    delay_in: Optional[float] = None
    delay_out: Optional[float] = None
    trigger_type: Optional[str] = Field(default=None, description="Go, Time, Follow, Sound or BPM")
    trigger_time: Optional[float] = None
    override: bool = Field(default=False, description="Change it although it was not read or was changed by someone else")


def _program(edits: list[CueEdit], sequence: int, dry_run: bool, allow_live: bool, backup: bool) -> str:
    items = []
    for edit in edits:
        k = _thousandths(edit.cue)
        trigger = {"type": edit.trigger_type, "time": edit.trigger_time} if edit.trigger_type else None
        if edit.trigger_time is not None and not _timed(edit.trigger_type):
            raise MA3Error(f'Cue {edit.cue:g}: trigger_time needs the trigger_type "Time" or "Follow". Nothing was stored.', code="bad_argument")
        items.append({
            "cue": k, "part": edit.part, "name": edit.name or None, "mode": edit.mode, "cue_only": edit.cue_only,
            "timing": _timing(edit.fade_in, edit.fade_out, edit.delay_in, edit.delay_out), "trigger": trigger,
            "looks": [{"fixtures": look.fixtures, "presets": look.presets, "values": list(look.values.items())} for look in edit.looks],
            "seen": connection.seen(k), "override": edit.override,
        })
    answer = _call("cue.program", changes=not dry_run, sequence=sequence, items=items, dry_run=dry_run,
                   allow_live=allow_live, backup=backup)
    return _show(answer)


@tool(changes=True, destructive=True)
def ma3_apply_preset_to_cue(
    preset: str,
    fixtures: str,
    cue: float,
    sequence: int = 0,
    part: int = 0,
    name: str = "",
    mode: Literal["merge", "overwrite"] = "merge",
    fade_in: Optional[float] = None,
    fade_out: Optional[float] = None,
    cue_only: bool = False,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    Put a preset into a cue without changing the stage. The cue stays linked to the preset.

    Works in Preview with a programmer of its own: applies the preset, stores, reads the cue
    back, and always clears up behind itself. Creates the cue (and the sequence) if needed.

    Args:
        preset: "4.1" or the name of the preset (see ma3_list_presets)
        fixtures: "1 Thru 10 + 15", "Group 5"
        cue: Cue number, for example 1 or 1.5
        sequence: 0 = selected sequence
        part: Cue part, 0 = the main part
        name: Name for the cue or part
        mode: For an existing cue: "merge" adds to it, "overwrite" replaces its content
        fade_in, fade_out: Seconds; left out = no change
        cue_only: Keep the following cues as they are (otherwise the change tracks on)
        dry_run: Only show what would be stored
        override: Change a cue that you did not read, or that changed since you read it
        allow_live: Go on although a running sequence would change the stage now
        backup: Copy the old cue to the sequence "MCP Backup" first
    """
    edit = CueEdit(cue=cue, part=part, name=name, mode=mode, cue_only=cue_only, fade_in=fade_in, fade_out=fade_out,
                   override=override, looks=[Look(fixtures=fixtures, presets=[preset])])
    return _program([edit], sequence, dry_run, allow_live, backup)


@tool(changes=True, destructive=True)
def ma3_set_cue_values(
    fixtures: str,
    values: dict[str, float],
    cue: float,
    sequence: int = 0,
    part: int = 0,
    name: str = "",
    mode: Literal["merge", "overwrite"] = "merge",
    fade_in: Optional[float] = None,
    fade_out: Optional[float] = None,
    cue_only: bool = False,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    Put attribute values into a cue without changing the stage.

    Like ma3_apply_preset_to_cue, but with plain values. Use a preset when there is one.

    Args:
        fixtures: "1 Thru 10 + 15", "Group 5"
        values: Percent for each attribute, for example {"Dimmer": 80, "Pan": 50}.
            ma3_list_attributes shows the names. Only what you name is stored, so name every
            color of a mix. "untouched" lists attributes that belong to these and were left
            alone, for example Tilt when you set Pan.
        cue, sequence, part, name, mode, fade_in, fade_out, cue_only, dry_run, override,
        allow_live, backup: see ma3_apply_preset_to_cue
    """
    edit = CueEdit(cue=cue, part=part, name=name, mode=mode, cue_only=cue_only, fade_in=fade_in, fade_out=fade_out,
                   override=override, looks=[Look(fixtures=fixtures, values=values)])
    return _program([edit], sequence, dry_run, allow_live, backup)


@tool(changes=True, destructive=True)
def ma3_program_cues(
    cues: list[CueEdit],
    sequence: int = 0,
    dry_run: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    Build several cues, or a cue with several looks, in one go without changing the stage.

    Everything is checked before the first cue is stored. If a cue fails, it stops there and
    tells which cues were stored. Later looks in a cue win over earlier ones.

    Args:
        cues: For example [{"cue": 1, "name": "Intro", "fade_in": 3, "looks": [
            {"fixtures": "Group 1", "presets": ["4.1"], "values": {"Dimmer": 80}},
            {"fixtures": "Group 2", "presets": ["2.5"]}]}]
        sequence: 0 = selected sequence
        dry_run, allow_live, backup: see ma3_apply_preset_to_cue
    """
    return _program([CueEdit.model_validate(c) for c in cues], sequence, dry_run, allow_live, backup)


# =============================================================================
# Command Execution
# =============================================================================


@tool(changes=True, destructive=True)
def ma3_command(command: str) -> str:
    """
    Run a raw grandMA3 command. Prefer the other tools: they check the result.

    Allowed without the mode "full" (they only touch your own programmer, but change the stage
    at once): "Fixture 1 Thru 10", "Group 1 + Group 3 At Full", "At 50", "At Preset 4.1",
    "ClearAll". Everything else needs the mode "full", which only the operator can set at the
    console.

    In a raw command use + to combine and Thru for ranges, and end commands that ask back
    (Store, Delete, Copy, Assign, Import, ...) with /NC, because otherwise a window opens at
    the console. Raw commands are not checked, not backed up, and not in the change log.

    Args:
        command: Command as it is typed at the console
    """
    return _show(_call("cmd", changes=True, command=command))


# =============================================================================
# Fixture Management
# =============================================================================


@tool()
def ma3_list_fixtures() -> str:
    """List all patched fixtures: ID (fid), name, DMX address, and how many cells they have."""
    return _show(_call("fix.list"))


@tool()
def ma3_list_attributes(fixture_id: int) -> str:
    """
    List the attributes of a fixture (Dimmer, Pan, Tilt, ColorRGB_R, ...), its cells included.

    Args:
        fixture_id: The fixture ID (FID)
    """
    return _show(_call("fix.attrs", fixture=fixture_id))


@tool()
def ma3_get_attribute(fixture_id: int, attribute: str) -> str:
    """
    Details of one attribute of a fixture: programmer value and DMX output.

    Args:
        fixture_id: The fixture ID (FID)
        attribute: Attribute name, for example "Dimmer"
    """
    return _show(_call("fix.attr", fixture=fixture_id, attribute=attribute))


@tool()
def ma3_get_fixture_value(fixture_id: int, attribute: str) -> str:
    """
    Value of one attribute in the live programmer, or in_programmer: false.

    Args:
        fixture_id: The fixture ID (FID)
        attribute: Attribute name
    """
    return _show(_call("prog.value", fixture=fixture_id, attribute=attribute))


@tool(changes=True)
def ma3_set_attribute_single(fixture_id: int, attribute: str, value: float, override: bool = False) -> str:
    """
    LIVE: select one fixture and set an attribute. Changes the stage at once.

    To change a cue use ma3_set_cue_values. End with ma3_clear_programmer.

    Args:
        fixture_id: The fixture ID (FID)
        attribute: Attribute name
        value: 0-100
        override: see ma3_set_attribute
    """
    return _show(_call("prog.set", changes=True, fixture=fixture_id, values=[[attribute, value]], override=override))


@tool()
def ma3_list_groups() -> str:
    """List all groups with number and name. Select them by number: "Group 17"."""
    return _show(_call("group.list"))


@tool()
def ma3_list_presets(pool: str = "") -> str:
    """
    List presets, for example {"preset": "4.1", "name": "Red", "pool": "Color"}.

    Args:
        pool: Number or name of one pool ("4" or "Color"); empty = all pools
    """
    return _show(_call("preset.list", pool=pool or None))


@tool()
def ma3_get_preset_usage(preset: str, sequence: Optional[int] = None) -> str:
    """
    Which cues use a preset? Ask this before you suggest changing or deleting one.

    Args:
        preset: "4.1" or its name
        sequence: Search only this sequence (0 = selected); left out = all sequences
    """
    return _show(_call("preset.usage", preset=preset, sequence=sequence))


# =============================================================================
# Programmer & Selection
# =============================================================================


@tool()
def ma3_get_selection() -> str:
    """List the fixtures that are selected for your user."""
    return _show(_call("sel.get"))


@tool(changes=True)
def ma3_select(fixture_spec: str) -> str:
    """
    LIVE: select fixtures in your programmer, replacing the selection.

    Only needed for live work. The tools that change cues take the fixtures directly.

    Args:
        fixture_spec: "1", "1 Thru 10", "Group 17", "Group 17 + Group 19 Thru 24",
            "Group \\"ALL MAC\\"", or "Clear"
    """
    return _show(_call("sel.set", changes=True, fixtures=fixture_spec))


def _fixtures_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fixtures: dict[Any, dict[str, Any]] = {}
    for row in rows:
        label = row.get("fixture")
        entry = fixtures.setdefault(label, {"fid": label, "name": row.get("name"), "values": 0})
        entry["values"] += 1
    return list(fixtures.values())


_OWNERS = (
    'owner "unknown": MA3 only tells whose value it is while that value is on stage. It is not in Blind, and not under a '
    "playback with a higher priority."
)


@tool()
def ma3_list_programmer() -> str:
    """
    List the fixtures with values in the live programmer, whether they are selected or not.

    Values of other users are included. ma3_list_programmer_detailed shows the values and whose
    they are.
    """
    answer = _call("prog.scan")
    rows = answer.result.pop("rows")
    fixtures = _fixtures_of(rows)
    unknown = sum(1 for row in rows if row.get("owner") == "unknown")
    return _show(answer, fixtures=fixtures, fixture_count=len(fixtures),
                 owners={"ours": sum(1 for r in rows if r.get("owner") == "ours"), "unknown": unknown,
                         "not_ours": sum(1 for r in rows if r.get("owner") == "not ours")},
                 note=_OWNERS if unknown else None)


@tool()
def ma3_list_programmer_detailed() -> str:
    """
    List every value in the live programmer, whether the fixture is selected or not.

    Fixtures with the same values are put together. "active": false marks values that were
    stored already; MA3 does not store them again. "owner" tells whose value it is: "ours",
    "not ours" (then "user" is who it belongs to) or "unknown". When two users set the same
    channel, MA3 only shows and stores the value that was set last.
    """
    answer = _call("prog.scan")
    rows = answer.result.pop("rows")
    unknown = any(row.get("owner") == "unknown" for row in rows)
    return _show(answer, values=group_rows(rows), total_fixtures=len(_fixtures_of(rows)), total_attributes=len(rows),
                 note=_OWNERS if unknown else None)


@tool(changes=True)
def ma3_clear_programmer() -> str:
    """
    Clear your own live programmer and selection (ClearAll). Works in every mode.

    Does not touch the programmers of other users. still_visible counts values that are not
    yours but that the console shows anyway.
    """
    return _show(_call("prog.clear", changes=True))


@tool(changes=True)
def ma3_set_attribute(attribute: str, value: float, override: bool = False) -> str:
    """
    LIVE: set an attribute on the selected fixtures. Changes the stage at once.

    To change a cue use ma3_set_cue_values. End with ma3_clear_programmer.

    Args:
        attribute: "Dimmer", "Pan", "Tilt", "ColorRGB_R", ... (see ma3_list_attributes)
        value: 0-100 (for Pan and Tilt 50 is the center)
        override: Go on although another user has values on the same channels. MA3 throws
            theirs away then, and they do not come back when you clear yours. Ask them first.
    """
    return _show(_call("prog.set", changes=True, values=[[attribute, value]], override=override))


@tool(changes=True)
def ma3_set_color(red: float, green: float, blue: float, override: bool = False) -> str:
    """
    LIVE: set the RGB color of the selected fixtures. Changes the stage at once.

    To change a cue use ma3_apply_preset_to_cue or ma3_set_cue_values. End with
    ma3_clear_programmer.

    Args:
        red, green, blue: 0-100
        override: see ma3_set_attribute
    """
    values = [["ColorRGB_R", red], ["ColorRGB_G", green], ["ColorRGB_B", blue]]
    return _show(_call("prog.set", changes=True, values=values, override=override))


@tool(changes=True)
def ma3_set_position(pan: float, tilt: float, override: bool = False) -> str:
    """
    LIVE: set pan and tilt of the selected fixtures. Changes the stage at once.

    To change a cue use ma3_apply_preset_to_cue or ma3_set_cue_values. End with
    ma3_clear_programmer.

    Args:
        pan, tilt: 0-100 (50 = center)
        override: see ma3_set_attribute
    """
    return _show(_call("prog.set", changes=True, values=[["Pan", pan], ["Tilt", tilt]], override=override))


# =============================================================================
# Cue Management
# =============================================================================


@tool(changes=True, destructive=True)
def ma3_store_cue(
    cue: float,
    name: str = "",
    sequence: int = 0,
    fade_in: Optional[float] = None,
    fade_out: Optional[float] = None,
    delay_in: Optional[float] = None,
    delay_out: Optional[float] = None,
    merge: bool = False,
    overwrite: bool = False,
    cue_only: bool = False,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    LIVE: store your live programmer to a cue, then read the cue back.

    Only for a look that you built on stage. Otherwise use ma3_apply_preset_to_cue,
    ma3_set_cue_values or ma3_program_cues. Call ma3_clear_programmer right after it. Values
    can be stored once: after a store they are not active any more.

    Args:
        cue: Cue number, for example 1 or 1.5
        name: Name of the cue
        sequence: 0 = selected sequence
        fade_in, fade_out, delay_in, delay_out: Seconds; left out = as MA3 does it (the out
            times follow the in times)
        merge: Add to an existing cue (this is what happens without overwrite)
        overwrite: Replace the content of an existing cue
        cue_only, dry_run, override, allow_live, backup: see ma3_apply_preset_to_cue
    """
    if merge and overwrite:
        raise MA3Error("Use merge or overwrite, not both. Nothing was stored.", code="bad_argument")
    k = _thousandths(cue)
    mode = "overwrite" if overwrite else "merge" if merge else None
    return _show(_call("cue.store", changes=not dry_run, cue=k, name=name or None, sequence=sequence, mode=mode,
                       timing=_timing(fade_in, fade_out, delay_in, delay_out), cue_only=cue_only, dry_run=dry_run,
                       seen=connection.seen(k), override=override, allow_live=allow_live, backup=backup))


@tool(changes=True, destructive=True)
def ma3_store_cue_part(
    cue: float,
    part: int,
    name: str = "",
    sequence: int = 0,
    fade_in: Optional[float] = None,
    delay_in: Optional[float] = None,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    LIVE: store your live programmer to a cue part, for a different timing within one cue.

    ma3_program_cues does the same without touching the stage ("part": 1).

    Args:
        cue: Cue number
        part: Part number (0 is the main part)
        name: Name of the part, for example "Color slow"
        sequence: 0 = selected sequence
        fade_in, delay_in: Seconds
        dry_run, override, allow_live, backup: see ma3_apply_preset_to_cue
    """
    k = _thousandths(cue)
    return _show(_call("cue.store", changes=not dry_run, cue=k, part=part, name=name or None, sequence=sequence,
                       timing=_timing(fade_in, delay_in=delay_in), dry_run=dry_run, seen=connection.seen(k),
                       override=override, allow_live=allow_live, backup=backup))


@tool(changes=True)
def ma3_set_cue_timing(
    cue: float,
    sequence: int = 0,
    fade_in: Optional[float] = None,
    fade_out: Optional[float] = None,
    delay_in: Optional[float] = None,
    delay_out: Optional[float] = None,
    snap_delay: Optional[float] = None,
    part: int = 0,
    name: Optional[str] = None,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Change times (and the name) of an existing cue. Returns the times as the console has them.

    Args:
        cue: Cue number
        sequence: 0 = selected sequence
        fade_in, fade_out, delay_in, delay_out: Seconds
        snap_delay: Delay for attributes that snap, such as gobos (seconds)
        part: Cue part, 0 = the main part
        name: New name for the cue or part
        dry_run: Only tell what would happen
        override: Change a cue that you did not read, or that changed since you read it
        allow_live: Go on although the cue is running and may be fading right now
    """
    k = _thousandths(cue)
    return _show(_call("cue.props", changes=not dry_run, cue=k, sequence=sequence, part=part, name=name,
                       timing=_timing(fade_in, fade_out, delay_in, delay_out, snap_delay), dry_run=dry_run,
                       seen=connection.seen(k), override=override, allow_live=allow_live))


@tool(changes=True)
def ma3_set_cue_trigger(
    cue: float,
    trigger_type: str,
    trigger_time: float = 0,
    sequence: int = 0,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Choose how a cue starts.

    Args:
        cue: Cue number
        trigger_type: "Go" (by hand), "Time" (some seconds after the previous cue started),
            "Follow" (when the previous cue is finished), "Sound" or "BPM"
        trigger_time: Seconds for "Time" and "Follow"
        sequence: 0 = selected sequence
        dry_run: Only tell what would happen
        override: Change a cue that you did not read, or that changed since you read it
        allow_live: Go on although the sequence is running and would then start this cue by
            itself, or not start it any more
    """
    k, timed = _thousandths(cue), _timed(trigger_type)
    # Changing the type resets the time, so 0 only has to be sent when a time makes sense.
    trigger = {"type": trigger_type, "time": trigger_time if timed else None}
    answer = _call("cue.props", changes=not dry_run, cue=k, sequence=sequence, trigger=trigger, dry_run=dry_run,
                   seen=connection.seen(k), override=override, allow_live=allow_live)
    if trigger_time and not timed:
        answer.warnings.append(f'trigger_time was left out: only the triggers "Time" and "Follow" have one, not "{trigger_type}".')
    return _show(answer)


@tool(changes=True, destructive=True)
def ma3_delete_cue(
    cue: float,
    sequence: int = 0,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    backup: bool = True,
) -> str:
    """
    Delete a cue. ma3_undo_change brings it back from the backup.

    Args:
        cue: Cue number
        sequence: 0 = selected sequence
        dry_run: Only show what the cue holds and which later cues would look different
        override, allow_live, backup: see ma3_apply_preset_to_cue
    """
    k = _thousandths(cue)
    return _show(_call("cue.delete", changes=not dry_run, cue=k, sequence=sequence, dry_run=dry_run,
                       seen=connection.seen(k), override=override, allow_live=allow_live, backup=backup))


@tool()
def ma3_get_change_log(limit: int = 20) -> str:
    """
    List what was changed through this server, newest first, with the change_id for
    ma3_undo_change. Raw commands and changes made at the console are not in it. "showfile" is
    only there for a change that was made in another show.

    Args:
        limit: Number of entries
    """
    answer = _call("log.read", limit=limit)
    showfile = answer.result.pop("showfile", None)
    entries = []
    for change in answer.result["changes"]:
        entry = {key: change.get(key) for key in ("id", "time", "client", "summary", "state", "undone_by")}
        if change.get("to_take_back"):
            entry["unfinished"] = f"Values that MA3 wrote are still in cue {', '.join(w['cue'] for w in change['to_take_back'])}. Undo {change.get('undo_of')} again."
        if change.get("show") != showfile:
            entry["showfile"] = change.get("show")
        backups = [t["backup"] for t in change.get("targets") or [] if t.get("backup")]
        if backups:
            entry["backup"] = {"sequence": backups[0]["sequence"], "cue": number(str(backups[0]["cue"] / 1000))}
        entries.append(entry)
    answer.result["changes"] = entries
    return _show(answer)


@tool(changes=True, destructive=True)
def ma3_undo_change(
    change_id: str, dry_run: bool = False, override: bool = False, allow_live: bool = False, backup: bool = True
) -> str:
    """
    Take back one of your changes: to cues, sequences, recipes, groups, presets, positions, the patch.

    Not possible for deleted fixtures. A clone can only be taken back while it is the last thing
    done at this station. Changes to addresses and fixtures need MCP_SETUP again.

    Only what that change touched goes back: after a change of a time, the values of a cue stay as
    they are. Values that MA3 wrote into later cues because of it (cue_only, tracking breaks) go out
    again, see "taken_back". Stops when somebody changed the same things since then. "does"
    lists what it did. An undo is a change too, so it can be undone with its own change_id.

    Args:
        change_id: From the result of the change, or from ma3_get_change_log
        dry_run: Only tell what would be done
        override: Go on although newer work on the same thing is lost. Ask the operator first.
        allow_live: Go on although the stage would change now
        backup: For cues: copy the cue as it is now to the sequence "MCP Backup" first
    """
    return _show(_call("change.undo", changes=not dry_run, id=change_id, dry_run=dry_run, override=override,
                       allow_live=allow_live, backup=backup))


@tool(changes=True)
def ma3_recover(override: bool = False) -> str:
    """
    Clean up after an edit that was interrupted, for example because the console restarted.

    Empties your own Preview programmer and leaves Preview. Use it when an error or
    ma3_status says so.

    Args:
        override: Also when no edit was interrupted: clears what somebody else left in the
            Preview programmer of your user. Ask the operator first.
    """
    return _show(_call("recover", changes=True, override=override))


# =============================================================================
# Playback
# =============================================================================


@tool(changes=True, destructive=True)
def ma3_goto_cue(cue: float, sequence: int = 0) -> str:
    """
    LIVE: jump to a cue. Changes the stage at once and needs the mode "full".

    Args:
        cue: Cue number
        sequence: 0 = selected sequence
    """
    return _show(_call("play.goto", changes=True, cue=_thousandths(cue), sequence=sequence))


@tool(changes=True, destructive=True)
def ma3_playback(action: str, sequence: int = 1) -> str:
    """
    LIVE: run a sequence. Changes the stage at once and needs the mode "full".

    Args:
        action: "go" or "next", "back" or "prev", "off", "top" (first cue), "pause"
        sequence: Sequence number (default 1; 0 = selected sequence)
    """
    return _show(_call("play.action", changes=True, action=action, sequence=sequence))


@tool(changes=True, destructive=True)
def ma3_assign_to_executor(
    object_type: str, object_number: int, page: int, executor: int, name: str = "", override: bool = False
) -> str:
    """
    Put an object on an executor. Stops when something else is on it already.

    Args:
        object_type: "Sequence", "Macro", ...
        object_number: Number of the object
        page: Page number
        executor: Executor number, for example 201
        name: New name for the object. An executor has no label of its own: it shows the name of
            what is on it, so this renames the sequence everywhere, also for the other users.
        override: Replace what is on the executor
    """
    return _show(_call("exec.assign", changes=True, object_type=object_type, object_number=object_number, page=page,
                       executor=executor, name=name or None, override=override))


@tool(changes=True)
def ma3_label_executor(page: int, executor: int, name: str) -> str:
    """
    Rename what is on an executor. An executor has no label of its own: it shows the name of its
    sequence or macro, so the new name appears everywhere, also for the other users.

    Args:
        page: Page number
        executor: Executor number, for example 201
        name: The new name
    """
    return _show(_call("exec.label", changes=True, page=page, executor=executor, name=name))


@tool()
def ma3_list_executors(page: int = 1) -> str:
    """
    List the executors of a page: number, label, what is on them, and whether it is running.

    Args:
        page: Page number
    """
    return _show(_call("exec.list", page=page))


@tool(changes=True, destructive=True)
def ma3_executor_fader(page: int, executor: int, value: float) -> str:
    """
    LIVE: move the master fader of an executor. Needs the mode "full".

    Args:
        page: Page number
        executor: Executor number, for example 201
        value: 0-100
    """
    return _show(_call("exec.fader", changes=True, page=page, executor=executor, value=value))


@tool(changes=True, destructive=True)
def ma3_executor_go(page: int, executor: int, action: str = "go") -> str:
    """
    LIVE: press a button of an executor. Changes the stage at once and needs the mode "full".

    Args:
        page: Page number
        executor: Executor number, for example 201
        action: "go", "back", "off", "top", "pause", "toggle", "on" or "flash"
    """
    return _show(_call("exec.go", changes=True, page=page, executor=executor, action=action))


@tool()
def ma3_get_current_cue(sequence: int = 0) -> str:
    """
    Which cue is a sequence in? When it is not running, last_cue is the one it was in.

    Args:
        sequence: 0 = selected sequence
    """
    return _show(_call("seq.current", sequence=sequence))


@tool()
def ma3_get_sequence_status(sequence: int = 0) -> str:
    """
    Playback state of a sequence: running or not, current cue, fader level.

    Args:
        sequence: 0 = selected sequence
    """
    return _show(_call("seq.status", sequence=sequence))


# =============================================================================
# Object Queries
# =============================================================================


@tool()
def ma3_query(address: str) -> str:
    """
    Name, class and number of children of any object.

    Args:
        address: "Sequence 1", "Sequence 1 Cue 3", "Page 1.201", "Group 5", ...
    """
    return _show(_call("obj.query", address=address))


@tool()
def ma3_get_property(address: str, property_name: str) -> str:
    """
    Value of one property, as the console shows it.

    Args:
        address: For example "Sequence 1 Cue 2"
        property_name: For example "Name", "CueInFade" or "TrigType"
    """
    return _show(_call("obj.get", address=address, property=property_name), address=address, property=property_name)


@tool()
def ma3_get_all_properties(address: str) -> str:
    """
    All properties of an object. The times and the name of a cue are in "part_0".

    Args:
        address: For example "Sequence 1 Cue 2"
    """
    return _show(_call("obj.props", address=address))


@tool()
def ma3_list_children(address: str) -> str:
    """
    List the direct children of an object, to explore the show.

    Args:
        address: For example "Sequence 1" or "Page 1"
    """
    return _show(_call("obj.children", address=address))


# =============================================================================
# Inspection & Verification Tools
# =============================================================================


@tool()
def ma3_get_cue_values(cue: float, sequence: int = 0, part: Optional[int] = None, tracked: bool = False) -> str:
    """
    Read the fixture values that are stored in a cue. Do this before you change it.

    Fixtures with the same values are put together:
    {"fixtures": "1 Thru 10", "preset": "4.1 Red", "attributes": {"ColorRGB_R": 100, ...}}

    Args:
        cue: Cue number
        sequence: 0 = selected sequence
        part: Only this part
        tracked: Also list values that come from earlier cues, with from_cue
    """
    k = _thousandths(cue)
    answer = _call("cue.values", cue=k, sequence=sequence, part=part, tracked=tracked)
    earlier = answer.result.pop("tracked", None)
    more = {"tracked_values": group_rows(earlier)} if earlier is not None else {}
    return _show(answer, **more)


@tool()
def ma3_get_cue_contents(cue: float, sequence: int = 0, part: Optional[int] = None) -> str:
    """
    Name, times, trigger, command and parts of a cue, and how many values each part holds.

    ma3_get_cue_values shows the values themselves. Before you change them, read them there.

    Args:
        cue: Cue number
        sequence: 0 = selected sequence
        part: Only this part
    """
    return _show(_call("cue.contents", cue=_thousandths(cue), sequence=sequence, part=part))


@tool()
def ma3_get_fixture_status(fixture_id: int) -> str:
    """
    One fixture: selected or not, its values in the live programmer, and its DMX output.

    Args:
        fixture_id: The fixture ID (FID)
    """
    return _show(_call("fix.status", fixture=fixture_id))


@tool()
def ma3_get_sequence_overview(
    sequence: int = 0, from_cue: Optional[float] = None, to_cue: Optional[float] = None
) -> str:
    """
    List the cues of a sequence: number, name, times, trigger, and whether they hold values.

    "release" marks a cue that ends the tracking: nothing from earlier cues goes on there.

    Args:
        sequence: 0 = selected sequence
        from_cue: First cue to list, for example 10
        to_cue: Last cue to list, for example 20
    """
    first, last = _thousandths(from_cue) if from_cue else None, _thousandths(to_cue) if to_cue else None
    answer = _call("seq.overview", sequence=sequence, **{"from": first, "to": last})
    connection.forget_missing(answer.result["sequence"], {c["k"] for c in answer.result["cues"]}, first or 0, last or math.inf)
    return _show(answer)


# =============================================================================
# Seeing the light
# =============================================================================


def _view(changes: bool = True, **args: Any) -> Answer:
    """Let the plugin take pictures. They are deleted when it fails."""
    pictures.remove(None)
    try:
        return _call("view", changes=changes, **args)
    except MA3Error as error:
        pictures.remove(error.request_id)
        raise


@tool(changes=True, pictures=True)
def ma3_look(cue: Optional[float] = None, sequence: int = 0, camera: str = "front", screen: int = 1, width: int = 1280) -> list:
    """
    See the light: a picture of the 3D view of the console.

    With a cue number, the cue is shown in Preview when its fade is complete. The stage does not
    change. The picture shows this cue with everything that tracks in, but no other sequence that
    may run next to it. Without a cue, you see the stage as it is now.

    For a moment the 3D view is on a screen of your own station, then the old view comes back.
    Use it after an edit to check what you built, and before and after to compare. Exact values
    are in ma3_get_cue_values: colors and levels in a picture are only an impression.

    Args:
        cue: Cue number. Without it: what is on stage now
        sequence: 0 = selected sequence
        camera: front, front left, left, back left, back, back right, right, front right or top. All of
            these fit the fixtures into the picture. Or the name or number of a camera from your camera pool
        screen: Screen of your station that shows the 3D view for a moment
        width: Width of the picture in pixels, 320 to 1920
    """
    answer = _view(sequence=sequence, cues=[_thousandths(cue)] if cue is not None else [], camera=camera, screen=screen, width=width)
    try:
        png = pictures.still(answer.request_id)
    finally:
        pictures.remove(answer.request_id)
    return [_show(answer), Image(data=png, format="png")]


@tool(changes=True, pictures=True)
def ma3_record(
    cues: list[float] = [], seconds: float = 5, sequence: int = 0, camera: str = "front", screen: int = 1, width: int = 960
) -> list:
    """
    Film the 3D view of the console, to judge fades, movement and effects.

    The cues are played one after the other in Preview, each for the given time. The stage does
    not change. The first one fades in from dark. Without cues, the stage is filmed as it is now.

    Returns the path of an MP4 file and an overview with pictures from the film. If you can watch
    videos, open the file. If you cannot, use the overview, or give the path to an agent that can.
    The film has 10 to 15 pictures per second and no sound: do not judge fast strobes by it.

    Args:
        cues: Cue numbers in the order to play them, for example [1, 2, 3]. Empty: the stage as it is now
        seconds: Time for each cue. All together can take 60 seconds. Longer than the fade of the cue, to see the result
        sequence: 0 = selected sequence
        camera: Like in ma3_look
        screen: Screen of your station that shows the 3D view meanwhile
        width: Width of the video in pixels, 320 to 1920. Less gives more pictures per second
    """
    answer = _view(sequence=sequence, cues=[_thousandths(cue) for cue in cues], seconds=seconds, camera=camera, screen=screen, width=width)
    result = answer.result
    times, total = result.pop("times"), seconds * max(1, len(cues))
    name = f"Sequence {result['sequence']} Cue {' '.join(c['cue'] for c in result['cues'][:5])}" if cues else "Stage"
    try:
        video, sheet, shown = pictures.film(answer.request_id, times, total, name)
    finally:
        pictures.remove(answer.request_id)
    text = _show(answer, video=str(video), seconds=total, pictures_per_second=round(len(times) / total, 1),
                 overview=f"3 pictures per line, taken at these seconds: {', '.join(map(str, shown))}")
    return [text, Image(data=sheet, format="png")]


# =============================================================================
# Groups and presets
# =============================================================================

# begin groups


@tool(changes=True, destructive=True)
def ma3_store_group(
    group: str,
    fixtures: str,
    name: str = "",
    mode: Literal["merge", "overwrite", "remove"] = "merge",
    override: bool = False,
    allow_live: bool = False,
    dry_run: bool = False,
) -> str:
    """
    Create a group, or change which fixtures are in it. Selects in Preview, so nothing changes on stage.

    The order of the fixtures counts in MA3, for example for effects and fans. "in_order" in the
    answer is the order in the group. A changed group also changes the recipes that use it.
    The old group is copied to a slot from 9001 on ("backup"), and ma3_undo_change brings it back.

    Args:
        group: Number, or the name of a group that exists
        fixtures: In the order that you want: "5 + 3 + 1", "10 Thru 1", "Group 5 + Group 7"
        name: Name for the group
        mode: For a group that exists: "merge" adds these at the end, "overwrite" replaces all,
            "remove" takes these out
        override: Change a group that exists. Without it this only creates new ones.
        allow_live: Go on although a running cue uses the group, or it is a group master
        dry_run: Only tell what would be stored
    """
    return _show(_call("group.store", changes=not dry_run, group=group, fixtures=fixtures, name=name or None, mode=mode,
                       override=override, allow_live=allow_live, dry_run=dry_run))


@tool(changes=True, destructive=True)
def ma3_store_preset(
    preset: str,
    looks: list[Look],
    name: str = "",
    mode: Literal["merge", "overwrite", "remove"] = "merge",
    scope: Literal["", "Selective", "Global", "Universal"] = "",
    override: bool = False,
    allow_live: bool = False,
    dry_run: bool = False,
) -> str:
    """
    Create a preset, or change its values. Builds the values in Preview, not in the live programmer.

    Every cue that uses the preset follows. "used_in" lists them; look at a dry_run and tell the
    operator before you change one. It stops when such values are on stage now. The old preset is
    copied to a slot from 9001 on ("backup"), and ma3_undo_change brings it back.

    Args:
        preset: "4.12" (pool 4, number 12), or the name of a preset that exists. Pools: 1 Dimmer,
            2 Position, 3 Gobo, 4 Color, 5 Beam, 6 Focus, 7 Control, 8 Shapers, 9 Video. They only
            take their own attributes; pools 21 to 25 take everything.
        looks: What it holds, for example
            [{"fixtures": "Group 1", "values": {"ColorRGB_R": 100, "ColorRGB_G": 40, "ColorRGB_B": 0}}].
            A look can also start from other presets: {"fixtures": "1", "presets": ["4.1"]}
        name: Name for the preset
        mode: For a preset that exists: "merge" adds or changes these values, "overwrite" replaces
            all, "remove" takes these attributes of these fixtures out (the numbers do not matter)
        scope: "Selective" is for exactly these fixtures, "Global" also for others of the same type,
            "Universal" for every fixture. Left out: as the preset or its pool is set, but Selective
            when the fixtures have different values. A Selective preset that cues use stays Selective
        override: Change a preset that exists. Without it this only creates new ones.
        allow_live: Go on although values of the preset are on stage or in a programmer now
        dry_run: Only tell what would be stored
    """
    items = [{"fixtures": look.fixtures, "presets": look.presets, "values": list(look.values.items())}
             for look in (Look.model_validate(look) for look in looks)]
    return _show(_call("preset.store", changes=not dry_run, preset=preset, looks=items, name=name or None, mode=mode,
                       scope=scope or None, override=override, allow_live=allow_live, dry_run=dry_run))


@tool(changes=True)
def ma3_label_object(kind: Literal["group", "preset"], ref: str, name: str = "", color: str = "", dry_run: bool = False) -> str:
    """
    Give a group or a preset a name, a color, or both. What is in it stays the same.

    Args:
        kind: "group" or "preset"
        ref: Number or name: "5", "4.12"
        name: The new name. Left out = no change
        color: "#FF8000", or the number or name of an appearance of the show, or "none". MA3 colors
            its pools with appearances, so for a new color one is made (from number 9001 on).
        dry_run: Only tell what would be changed
    """
    return _show(_call("pool.label", changes=not dry_run, kind=kind, ref=ref, name=name or None, color=color or None, dry_run=dry_run))


@tool(changes=True, destructive=True)
def ma3_copy_object(
    kind: Literal["group", "preset"],
    source: str,
    target: str,
    name: str = "",
    override: bool = False,
    allow_live: bool = False,
    dry_run: bool = False,
) -> str:
    """
    Copy a group or a preset, with its color.

    Args:
        kind: "group" or "preset"
        source: Number or name of the original: "5", "4.12"
        target: Number for the copy: "6", "4.13"
        name: Name for the copy
        override: Replace what is in the target. A backup is made, and ma3_undo_change brings it back.
        allow_live: Replace it although something on stage uses it now
        dry_run: Only tell what would be done
    """
    return _show(_call("pool.copy", changes=not dry_run, kind=kind, source=source, target=target, name=name or None,
                       override=override, allow_live=allow_live, dry_run=dry_run))


@tool(changes=True, destructive=True)
def ma3_delete_object(kind: Literal["group", "preset"], ref: str, override: bool = False, dry_run: bool = False) -> str:
    """
    Take a group or a preset out of its place. Tells what uses it and stops then.

    It is not lost: it is moved to a slot from 9001 on in the same pool ("moved_to") and called
    "MCP Backup ...". Cues and recipes that use it follow it there, so the stage never changes, and
    ma3_undo_change puts it back with all of its links. Only the operator deletes it for good.

    Args:
        kind: "group" or "preset"
        ref: Number or name: "5", "4.12"
        override: Go on although cues, recipes or others use it. Ask the operator first.
        dry_run: Only tell what uses it
    """
    return _show(_call("pool.delete", changes=not dry_run, kind=kind, ref=ref, override=override, dry_run=dry_run))


# end groups


# =============================================================================
# Recipes, phasers and MAtricks
# =============================================================================

# begin recipes
Spread = Union[float, list[float], Literal["none"], None]


def _spread(name: str, value: Spread) -> dict[str, Any]:
    """The fields of MA3 for one value, or for a range from the first to the last fixture."""
    if value is None:
        return {}
    if value == "none":
        return {f"{name}FromX": False, f"{name}ToX": False}
    if isinstance(value, list):
        if len(value) != 2:
            raise MA3Error(f"{name.lower()} needs one number or two, [from, to]. Nothing was changed.", code="bad_argument")
        return {f"{name}FromX": value[0], f"{name}ToX": value[1]}
    return {f"{name}FromX": value, f"{name}ToX": False}


@tool()
def ma3_get_recipes(cue: Optional[float] = None, sequence: int = 0, part: Optional[int] = None, preset: str = "") -> str:
    """
    Show the recipe lines of a cue or of a preset: what makes its values, and what the operator can edit.

    A line is a group, a preset, and how the preset is spread over the group (MAtricks: wings, phase,
    delay ...). "settings" has the fields that are set on the line, with the names of the console;
    X, Y and Z are the axes of the selection grid. "makes_nothing" marks a line without a result.
    "other_values" are values of the cue that were stored without a recipe.

    Args:
        cue: Cue number. Or use preset.
        sequence: 0 = selected sequence
        part: Only this part of the cue
        preset: Show the lines inside this preset instead, for example "21.2"
    """
    if (cue is None) == (not preset):
        raise MA3Error("Give either a cue or a preset.", code="bad_argument")
    if cue is None:
        return _show(_call("recipe.get", preset=preset))
    return _show(_call("recipe.get", cue=_thousandths(cue), sequence=sequence, part=part))


@tool(changes=True, destructive=True)
def ma3_set_recipe(
    cue: float, group: str = "", preset: str = "", line: int = 0, part: int = 0, sequence: int = 0,
    speed: Spread = None, phase: Spread = None, delay: Spread = None, fade: Spread = None,
    wings: Optional[int] = None, groups: Optional[int] = None, blocks: Optional[int] = None, width: Optional[int] = None,
    matricks: str = "", more: Optional[dict[str, Union[bool, float, str]]] = None, enabled: Optional[bool] = None,
    dry_run: bool = False, override: bool = False, allow_live: bool = False, backup: bool = True,
) -> str:
    """
    Add a recipe line to a cue or change one: an effect that the operator can still edit by hand.
    Creates the cue if needed. The values are made in a copy first, so nothing half done is on stage.

    A wave: a phaser preset (ma3_store_phaser) on a group with phase=[0, 360]. A higher phase comes later, so it
    runs from the first fixture to the last. From the center out: wings=2, phase=[360, 0]. The order is the
    selection grid of the group, X in a row. A later line wins over an earlier one. A new line also replaces
    values of the cue that were stored without a recipe.

    Args:
        cue, sequence, part: Where. sequence 0 = the selected one
        line: The line to change (see ma3_get_recipes), 0 = add one, which needs group and preset
        group: Number or name of a group
        preset: "21.40" or its name
        speed: Of a phaser, in BPM. This and the next three: one number, [first, last] fixture, or "none"
        phase: Degrees
        delay, fade: Seconds
        wings, groups, blocks, width: MAtricks on the X axis, 0 = none
        matricks: Number or name of a MAtricks from the pool, "none" = take it off. Fields of the line win.
        more: Other fields by their name at the console: {"XShift": 1, "YWings": 2, "PhaseToY": 90}.
            "none" clears one
        enabled: Switch the line on or off
        dry_run: Only check, and show the line as it is now
        override: Change a cue that you did not read, or that changed since you read it
        allow_live: Go on although a running sequence would change the stage now
        backup: Copy the old cue to the sequence "MCP Backup" first
    """
    k = _thousandths(cue)
    fields: dict[str, Any] = {**_spread("Speed", speed), **_spread("Phase", phase), **_spread("Delay", delay), **_spread("Fade", fade)}
    fields |= {name: v for name, v in {"XWings": wings, "XGroup": groups, "XBlock": blocks, "XWidth": width}.items() if v is not None}
    fields |= more or {}
    return _show(_call("recipe.set", changes=not dry_run, cue=k, sequence=sequence, part=part, line=line or None, group=group or None,
                       preset=preset or None, matricks=matricks or None, set=fields, enabled=enabled, dry_run=dry_run,
                       seen=connection.seen(k), override=override, allow_live=allow_live, backup=backup))


@tool(changes=True, destructive=True)
def ma3_delete_recipe(
    cue: float, line: int, part: int = 0, sequence: int = 0,
    dry_run: bool = False, override: bool = False, allow_live: bool = False, backup: bool = True,
) -> str:
    """
    Delete a recipe line of a cue, and the values that it makes. The lines behind it get new numbers.
    To keep the line without its values, use ma3_set_recipe with enabled=False.

    Args:
        cue: Cue number
        line: Number of the line, see ma3_get_recipes
        part: Cue part, 0 = the main part
        sequence: 0 = selected sequence
        dry_run: Only show which line it is
        override, allow_live, backup: see ma3_set_recipe
    """
    k = _thousandths(cue)
    return _show(_call("recipe.delete", changes=not dry_run, cue=k, sequence=sequence, part=part, line=line, dry_run=dry_run,
                       seen=connection.seen(k), override=override, allow_live=allow_live, backup=backup))


PerStep = Union[float, list[float], None]


@tool(changes=True)
def ma3_store_phaser(
    preset: str, steps: dict[str, list[float]], speed: Optional[float] = None, name: str = "", relative: bool = False,
    phase: Optional[dict[str, float]] = None, transition: PerStep = None, width: PerStep = None,
    accel: PerStep = None, decel: PerStep = None, dry_run: bool = False,
) -> str:
    """
    Store a phaser (an effect) as a new preset, for use in ma3_set_recipe.

    The preset is universal: it works for every fixture with these attributes. Every fixture does the same
    in it; the recipe spreads the phase over them. An existing preset is never overwritten. The stage does
    not change. ma3_undo_change moves the preset to the backups; what uses it goes along.

    Args:
        preset: Where: pool and free number, for example "21.40". Pool 21 takes all attributes.
        steps: The value of each step, in percent: {"Dimmer": [0, 100]} goes up and down,
            {"Dimmer": [100, 20, 20]} pulses
        speed: Beats per minute; the whole phaser takes one beat. The recipe can set another one.
        name: Name for the preset
        relative: Add the steps to the value that the fixture has (-100 to 100), for movement
        phase: Offset per attribute in degrees: {"Tilt": 90} with the same steps for Pan and Tilt is a circle
        transition: How much of a step is a fade, in percent: 100 = smooth, 0 = jumps. One number, or one per step
        width: How much of its time a step uses, in percent
        accel, decel: Soft start and end of a step, in percent
        dry_run: Only check
    """
    unknown = [a for a in phase or {} if a not in steps]
    if unknown:
        raise MA3Error(f"phase has {', '.join(unknown)}, but steps does not. Nothing was stored.", code="bad_argument")
    attributes = [{"attribute": a, "values": values, "phase": (phase or {}).get(a)} for a, values in steps.items()]
    return _show(_call("phaser.store", changes=not dry_run, preset=preset, attributes=attributes, speed=speed, name=name or None,
                       relative=relative or None, transition=transition, width=width, accel=accel, decel=decel, dry_run=dry_run))


@tool()
def ma3_list_matricks() -> str:
    """
    List the MAtricks in the pool: named ways to spread values over a selection, for ma3_set_recipe.
    "settings" has the fields that are set, with their names at the console.
    """
    return _show(_call("matricks.list"))
# end recipes


# =============================================================================
# Fixture positions in 3D
# =============================================================================

# begin positions


class Place(BaseModel):
    """Where some fixtures go. What is not given stays as it is."""

    model_config = ConfigDict(extra="forbid")

    fixtures: str = Field(description='For example "1 Thru 10 + 15" or "Group 5"')
    x: Optional[float] = Field(default=None, description="Meters, to the right as the audience sees it")
    y: Optional[float] = Field(default=None, description="Meters, to the back")
    z: Optional[float] = Field(default=None, description="Meters, up")
    rot_x: Optional[float] = Field(default=None, description="Degrees. Above 0 the beam goes to the back, below 0 to the audience")
    rot_y: Optional[float] = Field(default=None, description="Degrees. Above 0 the beam goes to the left as the audience sees it")
    rot_z: Optional[float] = Field(default=None, description="Degrees, counterclockwise as seen from above")


@tool()
def ma3_get_positions(fixtures: str = "") -> str:
    """
    Where fixtures are in the 3D space, and how they are turned.

    "relative_to" names the grouping fixture or truss that fixtures are in, with its own
    position: theirs are relative to it. "on_stage" is where they really are when it is moved or
    turned itself. "no_position_yet" lists the fixtures at 0, 0, 0. ma3_look shows it all.

    Args:
        fixtures: For example "1 Thru 10 + 15" or "Group 5". Empty: all fixtures with an ID
    """
    return _show(_call("pos.get", fixtures=fixtures))


@tool(changes=True, destructive=True)
def ma3_set_positions(items: list[Place], relative: bool = False, dry_run: bool = False, allow_live: bool = False) -> str:
    """
    Move or turn fixtures in the 3D space of the patch.

    This changes the 3D view, not the light, with one exception: fixtures that are aimed by XYZ
    values or a MArker turn when they are moved. It stops then. Pan and tilt values and presets stay
    as they are, so in 3D they point somewhere else afterwards. Fixtures in a grouping fixture move
    along with it. ma3_undo_change takes it back, and so does one Oops.

    A fixture without rotation hangs and points straight down. rot_x=180 stands on the floor and
    points up. MA3 turns around x first, then around y, then around z.

    Args:
        items: Fixtures with x, y, z in meters and rot_x, rot_y, rot_z in degrees, for example
            [{"fixtures": "1 Thru 4", "z": 6}, {"fixtures": "5", "x": -2, "rot_x": -30}]. What is not given stays
        relative: Move by these amounts instead of to these values
        dry_run: Only tell what would change
        allow_live: Go on although fixtures on stage would turn now. Ask the operator first.
    """
    places = [Place.model_validate(item).model_dump(exclude_none=True) for item in items]
    return _show(_call("pos.set", changes=not dry_run, items=places, relative=relative, dry_run=dry_run, allow_live=allow_live))


@tool(changes=True, destructive=True)
def ma3_arrange_fixtures(
    fixtures: str,
    shape: Literal["line", "grid", "circle"],
    start: Optional[list[float]] = None,
    end: Optional[list[float]] = None,
    center: Optional[list[float]] = None,
    columns: Optional[int] = None,
    spacing: Optional[list[float]] = None,
    radius: Optional[float] = None,
    from_angle: Optional[float] = None,
    to_angle: Optional[float] = None,
    upright: bool = False,
    turn_to_center: bool = False,
    rot_x: Optional[float] = None,
    rot_y: Optional[float] = None,
    rot_z: Optional[float] = None,
    dry_run: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Place fixtures in a line, a grid or a circle, in the order of the selection.

    Points are [x, y, z] in meters: x to the right as the audience sees it, y to the back, z up. For
    what it does to the light, see ma3_set_positions. Look at the result with ma3_look.

    Args:
        fixtures: For example "1 Thru 10" or "Group 5". "10 Thru 1" goes the other way
        shape: line (start, end), grid (center, columns, spacing) or circle (center, radius)
        start: Line: where the first fixture is
        end: Line: where the last fixture is
        center: Grid and circle: the point in the middle
        columns: Grid: fixtures per row. A row goes from left to right, the first one is in front (upright: on top)
        spacing: Grid: [between columns, between rows] in meters. Negative ones turn the order around
        radius: Circle: in meters
        from_angle: Circle: where the first fixture is, in degrees. 0 is right, 90 is at the back (upright: on top). Default 0
        to_angle: Circle: where it ends, for an arc like 0 to 180. Default 360, a full circle
        upright: Grid and circle: stand like a wall instead of lying flat
        turn_to_center: Circle: sets rot_z so that a rot_x above 0 tilts the beam to the center. Upright: the beam points at it
        rot_x: The same rotation for all of them. Without it, the rotation stays
        rot_y: The same for rot_y
        rot_z: The same for rot_z
        dry_run: Only tell what would change
        allow_live: Go on although fixtures on stage would turn now. Ask the operator first.
    """
    return _show(_call(
        "pos.arrange", changes=not dry_run, fixtures=fixtures, shape=shape, start=start, end=end, center=center, columns=columns, spacing=spacing,
        radius=radius, from_angle=from_angle, to_angle=to_angle, upright=upright, turn_to_center=turn_to_center, rot_x=rot_x, rot_y=rot_y,
        rot_z=rot_z, dry_run=dry_run, allow_live=allow_live))


# end positions


# =============================================================================
# The patch: existing fixtures
# =============================================================================

# begin patch


class PatchEdit(BaseModel):
    """What to change about some fixtures. Everything that is left out stays as it is."""

    model_config = ConfigDict(extra="forbid")

    fixtures: str = Field(description='For example "1 Thru 10 + 15", "Group 5" or "Multipatch 1"')
    name: Optional[str] = Field(default=None, description='For several fixtures it gets numbers: "Spot" or "Spot 11"')
    address: Optional[str] = Field(default=None, description=(
        'universe.address, for example "3.001". Several fixtures follow one after the other from there. "3.001,4.001" is for a fixture with two '
        'addresses; an empty place keeps that one. "none" unpatches.'))
    dmx_invert_pan: Optional[bool] = None
    dmx_invert_tilt: Optional[bool] = None
    offset_pan: Optional[float] = Field(default=None, description="Degrees, 0 for none")
    offset_tilt: Optional[float] = Field(default=None, description="Degrees, 0 for none")
    encoder_invert_pan: Optional[bool] = Field(default=None, description="Only how the encoder turns, not the output")
    encoder_invert_tilt: Optional[bool] = Field(default=None, description="Only how the encoder turns, not the output")
    invert_3d_pan: Optional[bool] = Field(default=None, description="Only the 3D view")
    invert_3d_tilt: Optional[bool] = Field(default=None, description="Only the 3D view")
    note: Optional[str] = Field(default=None, description='"" removes it')


@tool()
def ma3_get_patch(fixtures: str = "", universe: Optional[int] = None) -> str:
    """
    Read the patch: names, types, DMX addresses, inverts, offsets, layers, classes and notes.

    Without arguments you get an overview: how full each universe is, which fixtures have no
    address, and which use the same addresses ("conflicts").

    Args:
        fixtures: "1 Thru 10 + 15", "Group 5" or "Multipatch 1 Thru 4": all patch data of
            these. "channels" is how many DMX channels one needs. A list there, and an address
            like "3.001,4.001", is a fixture with several DMX addresses.
        universe: What is used and what is free in this universe
    """
    return _show(_call("patch.read", fixtures=fixtures, universe=universe))


@tool()
def ma3_find_addresses(fixtures: str = "", channels: Optional[int] = None, amount: int = 1, universe: int = 1) -> str:
    """
    Find the next free DMX addresses where fixtures fit one after the other.

    "address" is what ma3_set_patch needs for them. No fixture is split over two universes.

    Args:
        fixtures: Fixtures of the show that need a new place, for example "1 Thru 10". Their
            own addresses count as free.
        channels: Instead of fixtures: how many DMX channels one fixture needs
        amount: With channels: how many fixtures
        universe: Start looking in this universe
    """
    if bool(fixtures.strip()) == (channels is not None):
        raise MA3Error("Give either fixtures or channels.", code="bad_argument")
    return _show(_call("patch.find", fixtures=fixtures, channels=channels, amount=amount, universe=universe))


@tool(changes=True, destructive=True)
def ma3_set_patch(items: list[PatchEdit], dry_run: bool = False, override: bool = False, allow_live: bool = False) -> str:
    """
    Change the patch of fixtures that exist: name, note, DMX address, inverts and offsets.

    Addresses, dmx_invert_... and offset_... change the DMX output at once, so the operator has
    to unlock them at the console first (MCP_SETUP). Use dry_run=True before that: it shows
    what would change, which addresses are taken, and which fixtures are in use on stage now.
    All items are done at the same moment, so two fixtures can swap their addresses in one
    call. ma3_undo_change takes the call back.

    Args:
        items: One entry for each group of fixtures, for example
            [{"fixtures": "1 Thru 4", "address": "3.001"}, {"fixtures": "7", "name": "Front",
            "dmx_invert_pan": true}]. Only what is given changes. Several fixtures get addresses
            one after the other, each with the room it needs. One that does not fit into the
            rest of a universe starts the next one. address="none" unpatches.
        dry_run: Only tell what would happen
        override: Also use addresses that another fixture has. Both then follow the same DMX
            channels. Ask the operator first.
        allow_live: Also change fixtures that a cue or a programmer is controlling now. They can
            jump or go dark. Ask the operator first.
    """
    return _show(_call("patch.set", changes=not dry_run, items=[item.model_dump(exclude_none=True) for item in items],
                       dry_run=dry_run, override=override, allow_live=allow_live))


# end patch


# =============================================================================
# The patch: adding and deleting fixtures
# =============================================================================

# begin fixtures


@tool()
def ma3_list_fixture_types(search: str = "") -> str:
    """
    List the fixture types of the show: number, name, manufacturer, modes with the number of DMX
    addresses, and how many fixtures use each. ma3_add_fixtures can add these.

    Args:
        search: Also look for files in the fixture library whose name contains this, for example
            "aura". They are in "library" and can be imported with ma3_import_fixture_type
    """
    return _show(_call("fixtures.types", search=search or None))


@tool(changes=True)
def ma3_import_fixture_type(
    file: str, dry_run: bool = False, override: bool = False, allow_live: bool = False, save_show: bool = True
) -> str:
    """
    Get a fixture type from the library of the console into the show, to add fixtures of it.

    Needs the setup permission of the operator, like every change of the patch. For a moment the
    patch is locked for everybody else. ma3_undo_change takes the type out again if no fixture
    uses it.

    Args:
        file: Name of the file, from ma3_list_fixture_types(search="...")
        dry_run: Only tell whether it would work. Needs no permission
        override: Import it although the show has this fixture type already
        allow_live: Go on although there are values in a programmer, see ma3_add_fixtures
        save_show: Save the show under its name first (the default). MA3 keeps the file from
            before that in its backups
    """
    return _show(_call("fixtures.import", changes=not dry_run, file=file, dry_run=dry_run, override=override,
                       allow_live=allow_live, save_show=save_show))


@tool(changes=True)
def ma3_add_fixtures(
    type: str,
    amount: int,
    first_id: int,
    address: str = "",
    mode: str = "",
    name: str = "",
    layer: str = "",
    class_name: str = "",
    dry_run: bool = False,
    allow_live: bool = False,
    save_show: bool = True,
) -> str:
    """
    Add new fixtures to the patch, for example 12 spots from ID 101 on, starting at universe 3.

    Checks first that the fixture IDs and the DMX addresses are free, and never replaces
    anything. All fixtures are read back. They are at the origin in 3D and in no group. Needs the
    setup permission of the operator. Nobody may have the patch menu open. Use dry_run=True first
    and show the operator the list. ma3_undo_change deletes these fixtures again, as long as
    nobody has used or changed them.

    Args:
        type: Fixture type of the show, by its name or number, see ma3_list_fixture_types
        amount: How many, 1 to 200
        first_id: Fixture ID of the first one. The others follow
        address: "3.001" = exactly from there on, one after the other. "3" = the first place from
            universe 3 on where all of them fit. Empty = without an address
        mode: Name or number of the mode. Only needed when the type has several
        name: Name of the first one. A number at its end counts up: "Spot 1". Empty = type and ID
        layer: Layer for them. It has to exist
        class_name: Class for them. It has to exist
        dry_run: Only tell what would be added. Needs no permission
        allow_live: Go on although there are values in the programmer of somebody. When the patch
            changes, MA3 can activate more of these values, and the next store takes that along
        save_show: Save the show under its name first (the default). MA3 keeps the file from
            before that in its backups
    """
    return _show(_call("fixtures.add", changes=not dry_run, type=type, amount=amount, first_id=first_id, address=address or None,
                       mode=mode or None, name=name or None, layer=layer or None, dry_run=dry_run, allow_live=allow_live,
                       save_show=save_show, **{"class": class_name or None}))


@tool(changes=True, destructive=True)
def ma3_delete_fixtures(
    fixtures: str, dry_run: bool = False, override: bool = False, allow_live: bool = False, save_show: bool = True
) -> str:
    """
    Delete fixtures from the patch, with everything that was programmed for them.

    There is NO UNDO: MA3 cannot bring a deleted fixture back, not even with Oops, and adding it
    again does not bring its values back. The only way back is to load the show file that is
    saved right before. Always use dry_run=True first and show the operator "used_by": the
    groups, presets, sequences, worlds and layouts that lose these fixtures. Needs the setup
    permission of the operator. Nobody may have the patch menu open.

    Args:
        fixtures: Whole fixtures, for example "101 Thru 112 + 115" or "Group 5". At most 200
        dry_run: Only tell what would be deleted and what uses it. Needs no permission
        override: Delete them although something uses them, or although there are other fixtures
            inside them. Ask the operator first
        allow_live: Delete them although something is on stage from them now, or although there
            are values in the programmer of somebody, see ma3_add_fixtures
        save_show: Save the show under its name first (the default). Without that there is no way back
    """
    try:
        return _show(_call("fixtures.delete", changes=not dry_run, fixtures=fixtures, dry_run=dry_run, override=override,
                           allow_live=allow_live, save_show=save_show))
    finally:
        if not dry_run:
            connection.forget_all()  # the channels have other numbers now, also when only some fixtures are gone


# end fixtures


# =============================================================================
# Sequences and the order of cues
# =============================================================================

# begin sequences
def _cue_ranges(cues: float | str) -> list[list[int]]:
    """"1 + 3 Thru 5 + 8 Thru" -> [[1000, 1000], [3000, 5000], [8000]]"""
    ranges = []
    for piece in str(cues).split("+"):
        m = re.fullmatch(r"\s*(?:cue\s+)?(\d+(?:\.\d+)?)(?:\s*(thru)\s*(\d+(?:\.\d+)?)?)?\s*", piece, re.I)
        if not m:
            raise MA3Error(f'"{cues}" does not name any cues. Examples: 5, "2 Thru 8", "1 + 3 Thru 5", "10 Thru" (all from 10 on).', code="bad_argument")
        first = _thousandths(float(m[1]))
        ranges.append([first] if m[2] and not m[3] else [first, _thousandths(float(m[3] or m[1]))])
    return ranges


@tool(changes=True, destructive=True)
def ma3_move_cues(
    cues: float | str,
    to: float,
    step: Optional[float] = None,
    sequence: int = 0,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Move cues to other places in their sequence, or give them other numbers.

    Everything in the cues stays as it is. In a new order other values track into the cues
    behind the old and the new place: "tracks_into" lists the cues that look different then, by
    their new numbers. Renumbering in the same order changes no look. Stops when a cue that is
    not moved has one of the new numbers, also with override. Commands in macros and cues that
    name the old numbers are listed in "named_in_commands", but not changed.

    Args:
        cues: 5, "2 Thru 8", "1 + 3 Thru 5", "10 Thru" (all from 10 on)
        to: New number of the first of these cues
        step: Distance between the new numbers: cues "1 Thru", to 5, step 5 makes 5, 10, 15 ...
            Left out: the cues keep their distances
        sequence: 0 = selected sequence
        dry_run: Only show the new numbers and which cues would look different
        override: Move cues that changed since you read them, or that you did not read
        allow_live: Go on although a running sequence would change the stage now, or would go on
            to another cue next
    """
    ranges = _cue_ranges(cues)
    return _show(_call("cues.move", changes=not dry_run, cues=ranges, to=_thousandths(to), step=None if step is None else _thousandths(step),
                       sequence=sequence, dry_run=dry_run, override=override, allow_live=allow_live, seen=connection.seen_within(ranges)))


@tool(changes=True, destructive=True)
def ma3_copy_cues(
    cues: float | str,
    to: float,
    step: Optional[float] = None,
    from_sequence: int = 0,
    to_sequence: Optional[int] = None,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Copy cues with their parts, presets, times and triggers, also into another sequence.

    Copies what is stored in the cues, not what tracks into them. So a copy can look different
    at its new place. "tracks_into" lists the cues there that look different afterwards.

    Args:
        cues: 5, "2 Thru 8", "1 + 3 Thru 5", "10 Thru" (all from 10 on)
        to: Number of the first copy
        step: Distance between the numbers of the copies. Left out: the distances of the cues
        from_sequence: 0 = selected sequence
        to_sequence: Left out = the same sequence. It has to exist, see ma3_create_sequence
        dry_run: Only show the numbers and which cues would look different
        override: Replace cues that have these numbers already. They go to the sequence
            "MCP Backup", and ma3_undo_change brings them back
        allow_live: Go on although a running sequence would change the stage now, or would go on
            to another cue next
    """
    return _show(_call("cues.copy", changes=not dry_run, cues=_cue_ranges(cues), to=_thousandths(to), step=None if step is None else _thousandths(step),
                       sequence=from_sequence, to_sequence=to_sequence, dry_run=dry_run, override=override, allow_live=allow_live))


@tool(changes=True)
def ma3_create_sequence(
    sequence: int = 0,
    name: str = "",
    copy_from: Optional[int] = None,
    settings: Optional[dict[str, str | bool | int]] = None,
    dry_run: bool = False,
) -> str:
    """
    Create an empty sequence, or a copy of another one with all cues and settings.

    Never touches a sequence that exists. It is on no executor, see ma3_assign_to_executor.

    Args:
        sequence: Number, 0 = the next one behind the last sequence
        name: Has to be a new one, because MA3 changes a name that exists already
        copy_from: Number of the sequence to copy. Left out = an empty one
        settings: Like in ma3_set_sequence, for example {"tracking": false}
        dry_run: Only tell the number and what would be created
    """
    return _show(_call("seq.create", changes=not dry_run, sequence=sequence, name=name or None, copy_from=copy_from, settings=settings or None, dry_run=dry_run))


@tool(changes=True)
def ma3_set_sequence(
    sequence: int = 0,
    name: str = "",
    settings: Optional[dict[str, str | bool | int]] = None,
    dry_run: bool = False,
    allow_live: bool = False,
) -> str:
    """
    Change the name and the settings of a sequence. Shows them all with dry_run=True alone.

    Settings, most of them true or false: tracking, wrap_around, release_first_cue,
    restart_mode ("First Cue", "Current Cue", "Next Cue"), off_when_overridden, auto_start,
    auto_stop, auto_fix, auto_stomp, master_go ("None", "Go", "On", "Top"), priority ("Super",
    "Swap", "HTP", "Highest", "High", "LTP", "Low", "Lowest"), soft_ltp, swap_protect,
    kill_protect, speed_master and rate_master ("Speed1", "None"), playback_master
    ("Playback1", "None"), speed_scale, rate_scale ("One", "Mul2", "Div2"), speed_from_rate,
    use_executor_time, include_link_last_go, xfade_mode ("AB", "Split"), xfade_reload,
    cue_command, mib, mib_mode, auto_prepos, prefer_cue_appearance, note.

    Args:
        sequence: 0 = selected sequence
        name: New name. Empty = no change
        settings: For example {"wrap_around": false, "priority": "High"}
        dry_run: Only show what would change. Without name and settings: all settings as they are
            now, with their possible values
        allow_live: Go on although the sequence is running and the setting counts at once
    """
    return _show(_call("seq.set", changes=not dry_run, sequence=sequence, name=name or None, settings=settings or None, dry_run=dry_run, allow_live=allow_live))


@tool(changes=True, destructive=True)
def ma3_delete_sequence(sequence: int, dry_run: bool = False, override: bool = False, allow_live: bool = False) -> str:
    """
    Delete a sequence with all its cues.

    A complete copy stays at a number from 9900 on. ma3_undo_change brings the sequence back from
    it and puts it on its executors again, but in default size, with default buttons and faders,
    and does not start it.

    Args:
        sequence: Its number. Here 0 does not work
        dry_run: Only show what is in it and what uses it
        override: Delete it although it is on an executor or used elsewhere, or although you did
            not read its cues or they changed since then
        allow_live: Delete it although it is running. That switches it off
    """
    return _show(_call("seq.delete", changes=not dry_run, sequence=sequence, dry_run=dry_run, override=override, allow_live=allow_live,
                       seen=connection.seen_within([[1]], sequence)))
# end sequences


# =============================================================================
# Cloning
# =============================================================================

# begin clone
@tool(changes=True, destructive=True)
def ma3_clone(
    source: str,
    target: str,
    scope: str = "",
    mode: Literal["MergeLowPriority", "MergeHighPriority", "Overwrite"] = "MergeLowPriority",
    no_dependencies: bool = False,
    dry_run: bool = False,
    override: bool = False,
    allow_live: bool = False,
    save_show: bool = True,
) -> str:
    """
    Clone: give fixtures the same programming as others, in groups, worlds, presets and cues.

    Needs the setup permission, except for dry_run. Always do a dry_run first and show the
    operator its "pairs" and counts: add, replace, remove, and keep (what the target has and keeps).

    Args:
        source: The fixtures to copy from, as "101 Thru 108" or "Group 5". IDs of whole fixtures or groups
        target: The fixtures that get it, none of them in source. Paired in the order written. When there
            are more targets than sources, it starts again with the first source
        scope: "" = everything in the data pool. Or only "Sequence 1 Thru 5 + 8", "Sequence 9 Cue 2",
            "Preset 4 + Preset 2.1", "Group 3", "World 2"
        mode: MergeLowPriority keeps what the target has, MergeHighPriority replaces it where the source
            has something, Overwrite makes the target exactly like the source: it also leaves
            cues, presets and groups that the source is not in
        no_dependencies: With a scope, MA3 also clones in the presets and groups that its cues use.
            True leaves them alone
        dry_run: Only tell what would happen
        override: Allow replacing and removing what the target has
        allow_live: Allow changing what is on stage now. Only if the operator agrees
        save_show: Save the show file first, the safest way back
    """
    return _show(_call("clone.run", changes=not dry_run, source=source, target=target, scope=scope, mode=mode, no_dependencies=no_dependencies,
                       dry_run=dry_run, override=override, allow_live=allow_live, save_show=save_show))
# end clone


# =============================================================================
# Entry Point
# =============================================================================


def main():
    """Run the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
