"""The show that the tests work with, and the console that runs the real plugin."""

import inspect
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_ma3 import TIMES, Console  # noqa: E402

from ma3_mcp import ma3_comm, server  # noqa: E402
from ma3_mcp.errors import MA3Error  # noqa: E402


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """An exchange folder of its own. The tests never use the real one."""
    monkeypatch.setenv("MA3_IPC_DIR", str(tmp_path))
    for name in ("MA3_COMMAND_FILE", "MA3_RESPONSE_FILE", "MA3_TIMEOUT", "MA3_CLIENT_NAME", "MA3_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ma3_comm, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(ma3_comm, "GRACE_SECONDS", 0.05)
    return tmp_path


def build_show(console: Console) -> Console:
    """Ten spots, four PARs, a bar with four cells, some presets, and two sequences."""
    for fid in range(1, 11):
        console.add_fixture(fid)
    for fid in range(101, 105):
        console.add_fixture(fid, f"PAR {fid}", ("Dimmer",))
    console.add_fixture(201, "Bar 201", ("Dimmer",), cells=4)
    console.add_group(1, "Spots", list(range(1, 11)))
    console.add_group(2, "PARs", [101, 102, 103, 104])
    console.add_group(3, "Bars", [201])
    console.add_group(40, "Far away", [1])
    console.add_preset("1.1", "Half", {"Dimmer": 50})
    console.add_preset("2.1", "Center", {"Pan": 50, "Tilt": 50})
    red = console.add_preset("4.1", "Red", {"ColorRGB_R": 100, "ColorRGB_G": 0, "ColorRGB_B": 0})
    console.add_preset("4.2", "Blue", {"ColorRGB_R": 0, "ColorRGB_G": 0, "ColorRGB_B": 100})
    console.add_preset("21.1", "Specials", {"Dimmer": 70, "Zoom": 20}, fixtures=[1, 2, 3])

    main = console.add_sequence(1, "Main")
    main.add_cue(1, {(f, "Dimmer"): 80 for f in range(1, 11)}, "Intro", CueInFade=3)
    main.add_cue(2, {(f, c): (v, red) for f in range(1, 11) for c, v in red.values.items()}, "Verse", CueInFade=2, CueOutFade=5)
    main.add_cue(3, {(f, "Dimmer"): 100 for f in range(1, 11)}, "Chorus")
    main.add_cue(4.5, {(1, "Pan"): 10}, "Bridge")
    console.add_sequence(5, "Busking").add_cue(1, {(101, "Dimmer"): 30}, "Front")

    console.add_user("Admin", "Default")
    console.add_user("Guest", "Default")
    console.operator = console.add_user("LD")
    console.station = console.agent = console.add_user("MCP")
    console.operator.profile.selected_sequence = console.sequence(5)
    console.agent.profile.selected_sequence = main
    return console


@pytest.fixture
def idle_console(folder):
    """The console with the show, but the plugin is not started."""
    console = build_show(Console(folder))
    yield console
    console.freeze()


@pytest.fixture
def console(idle_console, agent):
    """The console with the plugin running. No test may open a window, leave an undo group open, or break the console."""
    idle_console.call()
    idle_console.run()
    yield idle_console
    idle_console.freeze()
    assert idle_console.popups == [], "a window would have opened at the console"
    assert idle_console.open_undo == []
    assert idle_console.frozen == [], "this question freezes the real console for good"
    assert not idle_console.dead, "copying a cue like this stops all playback of the real console"


# What may run outside Preview: switching, making backups, and undoing. Nothing of it uses the
# programmer or starts anything.
OUTSIDE = (r"^(Preview On|Preview Off|(Copy|Set|Delete) Sequence \d+ Cue .*|Assign (Filter|World) \d+ At Sequence \d+ Cue .*"
           r"|(Assign (Group|Preset|MAtricks) \S+ At|Cook) Sequence 99\d\d Cue .*|(Label|Delete|Move|Set) Preset .*)$")


@pytest.fixture
def stage(console):
    """
    The operator and the agent both have something on stage. The test fails when any of it
    changes, or when something is left in Preview.
    """
    console.operator.cmd("Fixture 1 Thru 3 At 55")
    console.operator.cmd("Fixture 1 At Preset 4.2")
    console.operator.cmd("Preview On")
    console.operator.cmd("Fixture 8 At 12")
    console.operator.cmd("Preview Off")
    console.agent.cmd("Fixture 6 At 44")
    console.agent.cmd("ClearSelection")
    before = console.stage(), console.operator.live, console.agent.live
    console.commands.clear()
    console.stage_changes.clear()
    yield console
    console.freeze()
    assert console.stage_changes == []
    assert (console.stage(), console.operator.live, console.agent.live) == before
    assert console.agent.env.name == "Normal"
    assert console.operator.previewed == {(8, "Dimmer"): 12}
    assert console.agent.previewed == {}
    outside = [text for who, env, text in console.commands if who == "MCP" and env == "Normal"]
    assert [text for text in outside if not re.match(OUTSIDE, text)] == []


@pytest.fixture
def agent(folder, monkeypatch):
    """A fresh MCP client."""
    connection = ma3_comm.Connection("test agent")
    monkeypatch.setattr(ma3_comm, "connection", connection)
    monkeypatch.setattr(server, "connection", connection)
    return connection


@pytest.fixture
def careful(monkeypatch):
    """
    Every tool is called with allow_live=False when a test does not say something else. Then an edit that
    would change the stage stops, which shows what the plugin knows about it.
    """
    for function in vars(server).values():
        parameters = inspect.signature(function).parameters.values() if inspect.isfunction(function) else ()
        if any(p.name == "allow_live" and p.default is True for p in parameters):
            defaults = [p for p in parameters if p.default is not p.empty]
            monkeypatch.setattr(function, "__defaults__", tuple(False if p.name == "allow_live" else p.default for p in defaults))


@pytest.fixture
def impatient(monkeypatch):
    """Gives up on the console after a moment instead of five seconds."""
    monkeypatch.setattr(ma3_comm, "get_timeout", lambda: 0.15)


def call(tool, *args, **kwargs) -> dict:
    """Runs a tool and reads its answer."""
    return json.loads(tool(*args, **kwargs))


def error(tool, *args, **kwargs) -> MA3Error:
    """Runs a tool that has to fail."""
    with pytest.raises(MA3Error) as caught:
        tool(*args, **kwargs)
    return caught.value


def spots(fids, values):
    return {(f, a): v for f in fids for a, v in values.items()}


def change_log(console: Console) -> list[dict]:
    """The lines of the change log file."""
    path = Path(console.global_vars.data["MCP_IPC_DIR"]) / "mcp_changes.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def edit_as_operator(console: Console, cue=2, sequence=1, what="Fixture 9 At 33") -> None:
    """The operator adds a value to a cue at the console. what: one command or several"""
    what = [what] if isinstance(what, str) else what
    for text in ("ClearAll", *what, f'Store Sequence {sequence} Cue {cue} /Merge /CueOnly "Off" /NoConfirmation', "ClearAll"):
        console.operator.cmd(text)


def state(console: Console, sequence=1) -> dict:
    """Everything about the cues of a sequence, as the console shows it."""
    def part(p):
        times = {name: p.Get(name, 1) for name in TIMES}
        return p.name, times, p.command, p.tracking_distance, {ui: (v.shown, v.preset and v.preset.name) for ui, v in p.values.items()}

    def cue(c):
        return c.trigger, c.trigger_time, c.release, c.breaks, c.asserts, {p.no: part(p) for p in c._kids}, c.allow_duplicates, c.note

    return {c.no: cue(c) for c in console.sequence(sequence).cues}


def look_of(console: Console, cue, sequence=1) -> dict[tuple, float]:
    """What a cue looks like on stage: its own values and what tracks in."""
    s = console.sequence(sequence)
    return {(console.channels[int(ui)][0].ref, console.attribute(ui)): v for ui, v in s.tracked(s.cue(cue).no).items()}


def play(console: Console, *commands) -> None:
    """
    The operator starts or stops something. The console does that a frame later, and what it
    changes on stage is not counted.
    """
    def done():
        with console.lock:
            return not any(s.waiting for s in console.pool.Sequences._kids)

    for text in commands:
        console.operator.cmd(text)
        console.wait(done)
    console.stage_changes.clear()


def by_agent(console: Console) -> list[str]:
    """What the agent changed on stage, without what the operator did."""
    return [why for why in console.stage_changes if why.startswith(("MCP", "SetProgPhaser"))]


def in_the_next_frame(console: Console, pattern: str, action) -> None:
    """
    Runs action once, in the frame after the next matching command of the plugin. In the frame of
    the command itself nobody else can do anything, see console.after().
    """
    console.commands.clear()

    def look():
        if console.sent(pattern):
            console.on_frame.remove(look)
            action()

    console.on_frame.append(look)


def when_reading(console: Console, action, cue=None, nth=1) -> None:
    """
    Runs action once, in the first frame after the plugin read the values of a cue for the nth
    time. So the operator can do something between two steps that send no command.
    """
    lua = console.lua.globals()
    real, left = lua["GetPresetData"], [nth]

    def read(handle, *args):
        k = getattr(getattr(handle, "_parent", None), "no", None)
        if cue is None or k == round(cue * 1000):
            left[0] -= 1
            console.now += 0.02  # a slow console: every read takes longer than a frame
        return real(handle, *args)

    def look():
        if left[0] <= 0 and look in console.on_frame:
            console.on_frame.remove(look)
            lua["GetPresetData"] = real
            action()

    lua["GetPresetData"] = read
    console.on_frame.append(look)
