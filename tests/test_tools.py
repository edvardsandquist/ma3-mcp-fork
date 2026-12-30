"""The MCP side: old names and arguments, descriptions, and how errors reach the client."""

import inspect
import json
import re
from pathlib import Path

import anyio
import area_recipes
import pytest
from areas import AREAS, collect
from conftest import call, error, state
from fake_ma3 import PLUGIN
from lupa import lua54, lua55
from mcp.server.fastmcp.exceptions import ToolError

import ma3_mcp
from ma3_mcp import ma3_comm, render, server
from ma3_mcp.errors import MA3Error

ROOT = Path(__file__).resolve().parent.parent

# Names, arguments and required arguments of the server that this one replaces.
OLD_TOOLS = {
    "ma3_command": ("command", 1),
    "ma3_list_fixtures": ("", 0),
    "ma3_list_attributes": ("fixture_id", 1),
    "ma3_get_attribute": ("fixture_id attribute", 2),
    "ma3_get_fixture_value": ("fixture_id attribute", 2),
    "ma3_set_attribute_single": ("fixture_id attribute value", 3),
    "ma3_list_groups": ("", 0),
    "ma3_get_selection": ("", 0),
    "ma3_select": ("fixture_spec", 1),
    "ma3_list_programmer": ("", 0),
    "ma3_clear_programmer": ("", 0),
    "ma3_set_attribute": ("attribute value", 2),
    "ma3_set_color": ("red green blue", 3),
    "ma3_set_position": ("pan tilt", 2),
    "ma3_store_cue": ("cue name sequence fade_in fade_out delay_in delay_out merge overwrite", 1),
    "ma3_store_cue_part": ("cue part name sequence fade_in delay_in", 2),
    "ma3_set_cue_timing": ("cue sequence fade_in fade_out delay_in delay_out snap_delay", 1),
    "ma3_set_cue_trigger": ("cue trigger_type trigger_time sequence", 2),
    "ma3_delete_cue": ("cue sequence", 1),
    "ma3_goto_cue": ("cue sequence", 1),
    "ma3_playback": ("action sequence", 1),
    "ma3_assign_to_executor": ("object_type object_number page executor name", 4),
    "ma3_label_executor": ("page executor name", 3),
    "ma3_list_executors": ("page", 0),
    "ma3_executor_fader": ("page executor value", 3),
    "ma3_executor_go": ("page executor action", 2),
    "ma3_get_current_cue": ("sequence", 0),
    "ma3_get_sequence_status": ("sequence", 0),
    "ma3_query": ("address", 1),
    "ma3_get_property": ("address property_name", 2),
    "ma3_get_all_properties": ("address", 1),
    "ma3_list_children": ("address", 1),
    "ma3_list_programmer_detailed": ("", 0),
    "ma3_get_cue_contents": ("cue sequence part", 1),
    "ma3_get_fixture_status": ("fixture_id", 1),
    "ma3_get_sequence_overview": ("sequence", 0),
}


def run(coroutine_function, *args):
    return anyio.run(coroutine_function, *args)


@pytest.fixture(scope="module")
def tools():
    return {t.name: t for t in run(server.mcp.list_tools)}


@pytest.mark.parametrize("name", OLD_TOOLS)
def test_old_names_and_arguments_still_work(tools, name):
    names, required = OLD_TOOLS[name]
    names = names.split()
    parameters = list(inspect.signature(getattr(server, name)).parameters.values())
    assert [p.name for p in parameters[: len(names)]] == names
    assert all(p.default is not inspect.Parameter.empty for p in parameters[required:])
    schema = tools[name].inputSchema
    assert schema.get("required", []) == names[:required]
    assert set(names) <= set(schema.get("properties", {}))


def test_every_tool_is_described(tools):
    assert len(tools) >= 50
    for t in tools.values():
        assert len(t.description or "") > 30, t.name
        function = inspect.signature(getattr(server, t.name))
        for argument in function.parameters:
            assert argument in t.description, f"{t.name} does not explain {argument}"


def test_annotations(tools):
    """Clients use these to decide what they ask the person about."""
    assert tools["ma3_get_cue_values"].annotations.readOnlyHint is True
    assert tools["ma3_delete_cue"].annotations.destructiveHint is True
    assert tools["ma3_playback"].annotations.readOnlyHint is False


def test_instructions():
    text = server.mcp.instructions
    names = {word.strip("(),.:;") for word in text.replace("\n", " ").split() if word.startswith(("ma3_", "(ma3_"))}
    assert names and all(hasattr(server, name.strip("(),.:;")) for name in names)
    assert text.index("ma3_apply_preset_to_cue") < text.index("ma3_store_cue")
    assert "ma3_clear_programmer" in text


def test_nothing_is_cut_off_by_the_client(tools):
    """Claude Code before 2.1.296 only showed the first 2,048 characters."""
    texts = {"instructions": server.mcp.instructions, **{t.name: t.description for t in tools.values()}}
    assert {name: len(text) for name, text in texts.items() if len(text) > 2048} == {}


def test_a_tool_over_mcp(console):
    async def go():
        content = await server.mcp.call_tool("ma3_apply_preset_to_cue", {"preset": "4.1", "fixtures": "1 Thru 5", "cue": 10, "fade_in": 0})
        return content

    result = run(go)
    blocks = result[0] if isinstance(result, tuple) else result
    answer = json.loads(blocks[0].text)
    assert answer["cues"][0]["values"] == 15
    assert len(console.cue_values(1, 10)) == 15


def test_nested_arguments_over_mcp(console):
    async def go():
        cues = [{"cue": 10, "looks": [{"fixtures": "1", "presets": ["4.1"], "values": {"Dimmer": 80}}], "fade_in": 0}]
        return await server.mcp.call_tool("ma3_program_cues", {"cues": cues})

    run(go)
    assert console.cue_values(1, 10)[(1, "Dimmer")] == 80


def test_an_error_over_mcp_tells_what_was_done(console):
    console.answer("^Store Sequence 1 Cue 11", "Cannot Create Object")

    async def go():
        looks = [{"fixtures": "1", "presets": ["4.1"]}]
        await server.mcp.call_tool("ma3_program_cues", {"cues": [{"cue": 10, "looks": looks}, {"cue": 11, "looks": looks}]})

    with pytest.raises(ToolError) as caught:
        run(go)
    text = str(caught.value)
    assert "Cannot Create Object" in text and "ran: yes" in text
    assert '"change_id"' in text and '"cue":10' in text


def refused(name, arguments) -> str:
    """The error of a tool that is called over MCP with wrong arguments."""
    async def go():
        await server.mcp.call_tool(name, arguments)

    with pytest.raises(ToolError) as caught:
        run(go)
    text = str(caught.value)
    assert "Nothing was run." in text and "[code: bad_argument, ran: no]" in text
    return text


@pytest.mark.parametrize("name, arguments, problem", [
    ("ma3_delete_cue", {"cue": 2, "dryrun": True}, "ma3_delete_cue has no argument dryrun. Its arguments: cue, sequence, dry_run,"),
    ("ma3_command", {"command": "ClearAll", "dry_run": True}, "ma3_command has no argument dry_run. Its arguments: command."),
    ("ma3_clear_programmer", {"sure": True, "all": 1}, "ma3_clear_programmer has no argument sure or all. Its arguments: none."),
    ("ma3_apply_preset_to_cue", {"preset": "4.1", "fixtures": "1", "cue": "one"}, "cue: Input should be a valid number"),
    ("ma3_apply_preset_to_cue", {"preset": "4.1", "fixtures": "1"}, "cue: Field required"),
    ("ma3_set_cue_values", {"fixtures": "1", "values": {"Dimmer": 5}, "cue": 2, "mode": "replace"}, "mode: Input should be 'merge' or 'overwrite'"),
    ("ma3_program_cues", {"cues": [{"cue": 8, "dry_run": True, "looks": [{"fixtures": "1", "values": {"Dimmer": 5}}]}]},
     "cues.0.dry_run: Extra inputs are not permitted"),
    ("ma3_program_cues", {"cues": [{"cue": 8, "looks": [{"fixtures": "1", "preset": "4.1", "values": {"Dimmer": 5}}]}]},
     "cues.0.looks.0.preset: Extra inputs are not permitted"),
])
def test_wrong_arguments_are_refused_before_anything_is_sent(console, name, arguments, problem):
    """A misspelled dry_run must not turn a question into a deletion."""
    call(server.ma3_get_cue_values, 2)
    before = state(console)
    assert problem in refused(name, arguments)
    assert console.sent() == [] and state(console) == before


def test_the_schemas_say_that_nothing_else_is_accepted(tools):
    assert {name for name, t in tools.items() if t.inputSchema.get("additionalProperties") is not False} == set()
    assert {name for name, d in tools["ma3_program_cues"].inputSchema["$defs"].items() if d.get("additionalProperties") is not False} == set()


@pytest.mark.parametrize("trigger", [{}, {"trigger_type": "Go"}, {"trigger_type": "BPM"}])
def test_a_trigger_time_needs_a_trigger_that_has_one(console, trigger):
    e = error(server.ma3_program_cues, [{"cue": 8, "trigger_time": 3, **trigger, "looks": [{"fixtures": "1", "values": {"Dimmer": 5}}]}])
    assert (e.code, e.ran) == ("bad_argument", "no") and 'needs the trigger_type "Time" or "Follow"' in str(e)
    assert console.sequence(1).cue(8) is None
    # The old tool took such calls, so it still does, but says so.
    call(server.ma3_get_cue_values, 3)
    r = call(server.ma3_set_cue_trigger, 3, trigger.get("trigger_type", "Sound"), 3)
    assert "trigger_time was left out" in r["warnings"][0]


def test_every_tool_that_changes_cues_can_do_a_dry_run(console, tools):
    """They can all tell what they would do, and none of them changes anything then."""
    area_recipes.with_recipes(console)
    call(server.ma3_get_cue_values, 2)
    change = call(server.ma3_set_cue_timing, 2, fade_in=1)["change_id"]
    call(server.ma3_select, "1")
    call(server.ma3_set_attribute, "Dimmer", 50)
    calls = {
        "ma3_apply_preset_to_cue": ("4.1", "1", 2), "ma3_set_cue_values": ("1", {"Dimmer": 5}, 2),
        "ma3_program_cues": ([{"cue": 2, "looks": [{"fixtures": "1", "presets": ["4.1"]}]}],), "ma3_store_cue": (2,),
        "ma3_store_cue_part": (2, 1), "ma3_set_cue_timing": (2, 0, 7), "ma3_set_cue_trigger": (2, "Time", 3), "ma3_delete_cue": (2,),
        "ma3_undo_change": (change,),
    }
    calls |= {name: args for name, args in collect("ARGUMENTS").items() if "dry_run" in tools[name].inputSchema["properties"]}
    assert set(calls) == {name for name, t in tools.items() if "dry_run" in t.inputSchema["properties"]}
    others = {"ma3_assign_to_executor", "ma3_recover", "ma3_set_attribute", "ma3_set_attribute_single", "ma3_set_color", "ma3_set_position"}
    assert set(calls) >= {name for name, t in tools.items() if "override" in t.inputSchema["properties"]} - others
    before = state(console), [area.look(console) for area in AREAS]
    for name, args in calls.items():
        assert call(getattr(server, name), *args, dry_run=True)["dry_run"] is True, name
        assert (state(console), [area.look(console) for area in AREAS]) == before, name
    assert console.sent("Store|Set Sequence|Delete|Copy|Move|Clone|Import|SaveShow") == console.sent("Set Sequence 1 Cue 2 Part 0")
    assert len(call(server.ma3_get_change_log)["changes"]) == 1


def test_waiting_for_the_console_does_not_block_the_server(console, impatient):
    """Tools run in a thread, so other requests are answered meanwhile."""
    console.freeze()
    ticks = []

    async def go():
        async with anyio.create_task_group() as group:
            async def tick():
                for _ in range(5):
                    await anyio.sleep(0.01)
                    ticks.append(1)

            group.start_soon(tick)
            with pytest.raises(ToolError):
                await server.mcp.call_tool("ma3_list_groups", {})
            assert len(ticks) == 5

    run(go)


# ---- for scripts --------------------------------------------------------------------------------


def test_cmd(console):
    assert ma3_mcp.cmd("Fixture 1 Thru 3 At 50") == "OK"
    assert ma3_mcp.cmd("ClearAll") == "OK"
    console.global_vars.data["MCP_MODE"] = "program"
    with pytest.raises(MA3Error, match="locked"):
        ma3_mcp.cmd("Go+")


def test_the_name_in_the_change_log(console, agent, monkeypatch):
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 10)
    monkeypatch.setenv("MA3_CLIENT_NAME", "Edit desk")
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 11)
    agent.name = None
    monkeypatch.delenv("MA3_CLIENT_NAME")
    call(server.ma3_apply_preset_to_cue, "4.1", "1", 12)
    assert [c["client"] for c in call(server.ma3_get_change_log)["changes"]] == ["MCP client", "Edit desk", "test agent"]


def test_the_readme_names_every_tool(tools):
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert set(re.findall(r"`(ma3_\w+)`", text)) == set(tools)
    settings = set(re.findall(r"`(MA3_\w+)`", text))
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert settings <= set(re.findall(r"^# (MA3_\w+)=", example, re.M))


def test_versions_match():
    assert f'version = "{ma3_mcp.__version__}"' in (ROOT / "pyproject.toml").read_text()
    assert f"local PROTOCOL = {ma3_comm.PROTOCOL}\n" in PLUGIN.read_text(encoding="utf-8")


@pytest.mark.parametrize("lua", [lua54, lua55], ids=["Lua 5.4", "Lua 5.5"])
def test_the_plugin_loads(lua):
    """Which Lua a console has depends on its version. Loading must not need anything from MA3."""
    main, cleanup = lua.LuaRuntime(unpack_returned_tuples=True).execute(PLUGIN.read_text(encoding="utf-8"))
    assert callable(main) and callable(cleanup)


# ---- rendering ----------------------------------------------------------------------------------


@pytest.mark.parametrize("labels, text", [
    ([], ""), ([1], "1"), ([1, 2], "1 + 2"), ([3, 1, 2], "1 Thru 3"), ([1, 2, 3, 7, 9, 10, 11], "1 Thru 3 + 7 + 9 Thru 11"),
    (["201.1", "201.2", "201.3", 5], "5 + 201.1 Thru 3"), (["201.1", "202.2"], "201.1 + 202.2"), ([1, 1], "1"), (["Hazer"], '"Hazer"'),
])
def test_fixture_ranges(labels, text):
    assert render.fixture_ranges(labels) == text


def test_fixtures_with_the_same_look_are_grouped():
    rows = [{"fixture": f, "attribute": a, "value": v} for f in (1, 2, 3) for a, v in (("Pan", 10), ("Tilt", 20 if f < 3 else 30))]
    assert render.group_rows(rows) == [
        {"fixtures": "1 + 2", "attributes": {"Pan": 10, "Tilt": 20}}, {"fixtures": "3", "attributes": {"Pan": 10, "Tilt": 30}}]


def test_phasers_are_shown_with_their_steps():
    rows = [{"fixture": 1, "attribute": "Pan", "steps": [{"value": 10}, {"value": 90}], "speed": 60}]
    assert render.group_rows(rows) == [{"fixtures": "1", "attributes": {"Pan": {"steps": [{"value": 10}, {"value": 90}], "speed": 60}}}]
