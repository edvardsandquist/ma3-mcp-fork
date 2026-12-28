"""A stand-in for grandMA3 onPC, so that the real plugin can be tested without a console.

It models what the plugin relies on: several users with their own profile, programmer and
Preview, selections, cues with parts and tracking, presets, groups, executors, playback, and
the stage output that results from all of it.

Commands are parsed strictly: anything unknown is a "Syntax Error". Traps of the real console
are built in, for example that a Store with an empty programmer answers OK and writes an empty
cue. Most of them were measured on onPC 2.5.1 by https://github.com/bdstark/gma3-mcp.
Behaviour that could not be confirmed on a console can be switched in ``Quirks``, so that the
tests cover both ways it might be.
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from lupa import lua54, lua55

PLUGIN = Path(__file__).resolve().parent.parent / "plugin" / "mcp_server.lua"
# onPC 2.5.1 comes with Lua 5.5, earlier versions with 5.4. MA3_LUA=5.4 runs the tests with that.
LUA = {"5.4": lua54, "5.5": lua55}[os.environ.get("MA3_LUA", "5.5")]

COLORS = ("ColorRGB_R", "ColorRGB_G", "ColorRGB_B")
ATTRIBUTES = ("Dimmer", "Pan", "Tilt", *COLORS, "Zoom")
DEFAULTS = {"Dimmer": 0.0, "Pan": 50.0, "Tilt": 50.0, **dict.fromkeys(COLORS, 100.0), "Zoom": 50.0}
TIMES = {"cueinfade": "CueInFade", "cueoutfade": "CueOutFade", "cueindelay": "CueInDelay",
         "cueoutdelay": "CueOutDelay", "snapdelay": "SnapDelay"}


@dataclass
class Quirks:
    """Things that may be different on a real console, and faults to test the checks with."""

    leak: str = ""  # GetProgPhaser shows values of other users: "" no, "under" or "over" our own
    shared_preview: bool = False  # one Preview programmer for the whole session
    transfer_programmer: bool = False  # Preview starts with a copy of the live programmer
    preview_stuck: str = ""  # "on": Preview On does nothing; "off": Preview Off does nothing
    store_nothing: bool = False  # Store answers OK but saves no values
    store_foreign: bool = False  # Store also takes the values of other users
    copy_drops: bool = False  # Copy loses a value
    copy_bakes: bool = False  # Copy turns the values of a recipe into plain ones
    copy_keeps_props: bool = True  # an overwriting Copy leaves name and timing of the target alone
    copy_keeps_flags: bool = True  # Copy takes Release, Break, Assert and the tracking distance along
    cue_only_always: bool = False  # the store setting "Cue Only" also counts for Copy and Delete
    cue_only_keeps_removed: bool = False  # Cue Only also protects values that an overwrite takes out
    cue_only_keeps_new: bool = True  # it stops attributes that no earlier cue uses. A tracking break too
    breaks_hold: str = "all"  # what a cue with a tracking break is protected from: "all" edits, "store", "" nothing
    ignore_set: str = ""  # changes nothing: "command" only the Set command, "always" also Handle:Set
    unset_word: str = "None"  # what makes an out time follow the in time again
    unset_flag: str = "No"  # what takes a Release, a Break, an Assert or a tracking distance away
    clear_fails: bool = False  # ClearAll answers OK but clears nothing
    plus_replaces: bool = False  # "+ Fixture 5" starts a new selection instead of adding to it
    values_unreadable: bool = False  # GetPresetData returns nothing
    phaser_mask: int = 64  # mask_active_phaser of a value that is not active any more


@dataclass
class Value:
    """One channel in a programmer or in a cue."""

    level: float
    preset: "Preset | None" = None
    active: bool = True
    steps: tuple = ()  # the levels of a phaser; empty for a fixed value
    by_hand: bool = False  # changed after the preset was applied. The link still shows until the store.
    cooked: bool = False  # made by a recipe
    step_presets: tuple = ()  # a phaser can have another preset in each step
    relative: "Preset | None" = None  # the preset of the relative part, which adds its own level

    @property
    def shown(self):
        return self.steps or self.level

    def stored(self) -> "Value":
        """What a store makes of a programmer value."""
        return Value(self.level, None if self.by_hand else self.preset, False, self.steps, step_presets=self.step_presets,
                     relative=self.relative)


def time_text(seconds: float, frames: int = 0, letters: bool = True, days: bool = True) -> str:
    """
    A time as the console writes it: 3.00, 1m30.00, 1h00m00.00, 1d03h46m40.00

    The user profile decides how. frames: parts of a second are frames, 1m30:12 instead of
    1m30.50. letters: off is 1:30.00 and 1.03:46:40.00. days: off is 27h46m40.00.
    """
    whole, part = divmod(round(seconds, 2), 1)
    minutes, rest = divmod(int(whole), 60)
    hours, minutes = divmod(minutes, 60)
    day, hours = divmod(hours, 24) if days else (0, hours)
    end = f":{int(part * frames + 0.5):02d}" if frames else f"{part:.2f}"[1:]
    if letters:
        if day:
            return f"{day}d{hours:02d}h{minutes:02d}m{rest:02d}{end}"
        if hours:
            return f"{hours}h{minutes:02d}m{rest:02d}{end}"
        return f"{minutes}m{rest:02d}{end}" if minutes else f"{rest}{end}"
    if day:
        return f"{day}.{hours:02d}:{minutes:02d}:{rest:02d}{end}"
    if hours:
        return f"{hours}:{minutes:02d}:{rest:02d}{end}"
    return f"{minutes}:{rest:02d}{end}" if minutes else f"{rest}{end}"


def clean_name(text: str) -> str:
    """The characters that the console removes from a name."""
    return re.sub(r'[\\"$&*?,.;^{}|~]', "", text).strip()


# ---- show objects ------------------------------------------------------------


class Handle:
    """What Lua gets as a userdata object."""

    kind = "Object"

    def __init__(self, show: "Show", no=None, name="", parent=None):
        self._show, self.no, self.name, self._parent = show, no, name, parent
        self._kids: list[Handle] = []
        self._props: dict[str, object] = {}
        self._valid = True
        self._locked = False

    def GetClass(self):
        return self.kind

    def Addr(self):
        above = self._parent.Addr() + "." if self._parent is not None else ""
        return f"{above}{self.no if self.no is not None else self.name}"

    def Parent(self):
        return self._parent

    def Children(self):
        return self._show.table(self._kids)

    def Count(self):
        return len(self._kids)

    def Ptr(self, i):
        return self._kids[i - 1] if 0 < i <= len(self._kids) else None

    def IsLocked(self):
        return self._locked

    def _property(self, name: str):
        """Value of a property as (text, raw), or None."""
        key = name.lower()
        if key == "name":
            return self.name, self.name
        if key == "no":
            return str(self.no), self.no
        if key in self._props:
            v = self._props[key]
            return (v, v) if isinstance(v, Handle) else (str(v), v)
        return None

    def Get(self, name, role=None):
        found = self._property(name)
        if found is None:
            return None
        return found[0] if role is not None else found[1]

    def Set(self, name, value, *_):
        self._props[name.lower()] = value

    def _names(self):
        return ["Name", "No", *self._props]

    def PropertyCount(self):
        return len(self._names())

    def PropertyName(self, i):
        return self._names()[i]


class Fixture(Handle):
    """A fixture, a cell of one, or a fixture inside a grouping fixture."""

    kind = "Fixture"

    def __init__(self, show, index, fid, name, attributes, patch="", parent=None, no=None):
        super().__init__(show, no=no if fid is None else fid, name=name, parent=parent)
        self.index = index
        self.fid = "None" if fid is None else fid
        self.cid = "None"
        self.patch = patch
        self.attributes = attributes
        self.channels: list[int] = []

    @property
    def is_cell(self):
        return self.fid == "None"

    @property
    def above(self) -> "list[Fixture]":
        """The fixtures that this one is in, from the inside out."""
        return [self._parent, *self._parent.above] if isinstance(self._parent, Fixture) else []

    @property
    def owner(self) -> "Fixture":
        """The fixture with the ID that a cell belongs to."""
        return self._parent.owner if self.is_cell else self

    @property
    def ref(self):
        """201 for a fixture, "201.3" for a cell."""
        return f"{self._parent.ref}.{self.no}" if self.is_cell else self.fid


class Preset(Handle):
    kind = "Preset"

    def __init__(self, show, no, name, parent, values, fixtures=None):
        super().__init__(show, no, name, parent)
        self.values = values  # {attribute: level, or the levels of a phaser}
        self.fixtures = fixtures  # only for these fixture IDs, None = for all


class Part(Handle):
    kind = "Part"

    def __init__(self, show, no, parent):
        super().__init__(show, no, "", parent)
        self.times: dict[str, float] = {}
        self.command = ""
        self.values: dict[int, Value] = {}
        self.tracking_distance = ""  # "5": its values track until cue 5; "Δ+2": until 2 more than its own number

    @property
    def last_cue(self) -> float:
        """The number of the last cue that its values track into."""
        if not self.tracking_distance:
            return float("inf")
        number = round(float(self.tracking_distance.removeprefix("Δ+")) * 1000)
        return self._parent.no + number if self.tracking_distance.startswith("Δ") else number

    def _property(self, name):
        key = name.lower()
        if key in TIMES:
            v = self.times.get(key)
            if v is None and key in ("cueoutfade", "cueoutdelay"):
                return "CueTiming", None  # follows the in time until it gets one of its own
            return self._show.time_text(v or 0), v or 0.0
        if key == "command":
            return self.command, self.command
        if key == "part":
            return str(self.no), self.no
        if key == "owndatapresent":
            return ("Yes", True) if self.values else ("No", False)
        if key == "duration":
            v = (self.times.get("cueinfade") or 0) + (self.times.get("cueindelay") or 0)
            return self._show.time_text(v), v
        if key == "trackingdistance":
            return self.tracking_distance, self.tracking_distance
        return super()._property(name)

    def write(self, name, value):
        """What Set does here. A value that makes no sense is ignored without a word."""
        key = name.lower()
        if key == "name":
            self.name = clean_name(value)
        elif key == "command":
            self.command = value
        elif key in TIMES and re.fullmatch(r"\d+(\.\d+)?", value):
            self.times[key] = float(value)
        elif key in TIMES and value == self._show.quirks.unset_word:
            self.times.pop(key, None)
        elif key == "trackingdistance" and re.fullmatch(r"(Δ\+)?\d+(\.\d+)?", value):
            self.tracking_distance = value
        elif key == "trackingdistance" and value == self._show.quirks.unset_flag:
            self.tracking_distance = ""

    def Set(self, name, value, *_):
        if self._show.quirks.ignore_set != "always" and not self._parent._parent._locked:
            self.write(name, str(value))

    def _names(self):
        return ["Name", "No", "Part", "Command", "OwnDataPresent", "Duration", "TrackingDistance", *TIMES.values()]


class Cue(Handle):
    kind = "Cue"

    def __init__(self, show, no, parent, name=""):
        super().__init__(show, no, name, parent)
        self.trigger, self.trigger_time = "Go", 0.0
        self.release = False  # ends the tracking of everything before it
        self.breaks = self.asserts = False
        self.break_filter: set | None = None  # attributes that the break stops, None for all
        self.allow_duplicates = False  # several parts may hold the same attribute

    @property
    def name(self):
        return self._kids[0].name if self._kids else self._own_name

    @name.setter
    def name(self, value):
        self._own_name = value

    def part(self, no) -> Part | None:
        return next((p for p in self._kids if p.no == no), None)

    def add_part(self, no) -> Part:
        p = Part(self._show, no, self)
        self._kids.append(p)
        self._kids.sort(key=lambda q: q.no)
        return p

    def _property(self, name):
        key = name.lower()
        if key == "trigtype":
            return self.trigger, self.trigger
        if key == "trigtime":
            return self._show.time_text(self.trigger_time), self.trigger_time
        if key == "release":
            by_sequence = self in self._parent.cues[:1] and self._parent._props["releasefirstcue"] == "Yes"
            return ("Yes" if self.release else "<Yes>" if by_sequence else ""), self.release or by_sequence
        if key == "break":
            return "Yes" if self.breaks else "#FFFFFFFFFFFFFFFF", self.breaks
        if key == "assert":
            return "Yes" if self.asserts else "None", self.asserts
        return super()._property(name)

    def write(self, name, value):
        key = name.lower()
        if key == "trigtype" and value in ("Go", "Time", "Follow", "Sound", "BPM"):
            if self.trigger != value:
                self.trigger_time = 0.0  # changing the type resets the time
            self.trigger = value
        elif key == "trigtime":
            self.trigger_time = float(value)
        elif key in ("release", "break", "assert") and value in ("Yes", self._show.quirks.unset_flag):
            setattr(self, {"release": "release", "break": "breaks", "assert": "asserts"}[key], value == "Yes")

    def Set(self, name, value, *_):
        """Name and times belong to part 0. Here they are ignored."""
        if self._show.quirks.ignore_set != "always" and not self._parent._locked:
            self.write(name, str(value))

    def _names(self):
        return ["Name", "No", "TrigType", "TrigTime", "Release", "Break", "Assert"]


class Playable:
    """Fader and running state, for sequences and executors."""

    fader = 100.0

    def GetFader(self, args):
        assert args["token"] == "FaderMaster"
        return self.fader

    def SetFader(self, args):
        assert args["token"] == "FaderMaster"
        self.fader = args["value"]
        self._show.note_stage("SetFader")


class Sequence(Playable, Handle):
    kind = "Sequence"

    def __init__(self, show, no, name="", parent=None):
        super().__init__(show, no, name, parent)
        off, zero = Cue(show, 4294967295, self, "OffCue"), Cue(show, 0, self, "CueZero")
        off.release = True
        self._kids = [off, zero]  # another sequence can share this list: Assign Sequence 1 At Sequence 2
        self._props = {"priority": "LTP", "master": "100", "speed": "Speed1", "rate": "1.0",
                       "tracking": "Yes", "wraparound": "Yes", "releasefirstcue": "Yes"}
        self.running, self.current = False, None
        self.gone_round = False  # it went from the last cue to the first one
        self.seen_running = False  # HasActivePlayback tells the truth a frame later

    @property
    def cues(self) -> list[Cue]:
        return self._kids[2:]

    def cue(self, number) -> Cue | None:
        k = round(float(number) * 1000)
        return next((c for c in self.cues if c.no == k), None)

    def add_cue(self, number, values=None, name="", **times) -> Cue:
        """Test helper. values: {(fid, attribute): level or (level, preset)}"""
        c = Cue(self._show, round(float(number) * 1000), self)
        self._kids.append(c)
        self._kids[2:] = sorted(self._kids[2:], key=lambda q: q.no)
        p = c.add_part(0)
        p.name = name
        p.times = {k.lower(): v for k, v in times.items()}
        for (fid, attribute), v in (values or {}).items():
            level, preset = v if isinstance(v, tuple) else (v, None)
            p.values[self._show.ui(fid, attribute)] = Value(level, preset, False)
        return c

    def HasActivePlayback(self):
        return self.seen_running

    @property
    def CurrentCue(self):
        """The cue it is in, or was in: it stays after Off."""
        return self.current

    def _property(self, name):
        if name.lower() == "currentcue":
            return (f"[{self.current.name}]" if self.current else ""), self.current
        return super()._property(name)

    def releases(self, cue: Cue) -> bool:
        """Whether nothing from before tracks into this cue."""
        first = cue is self.cues[0] and self._props["releasefirstcue"] == "Yes"
        return cue.release or first or self._props["tracking"] == "No"

    def tracked(self, k, after_a_round=False) -> dict[int, float]:
        """{channel: level} in cue k, with what tracks in."""
        layers: dict[int, list[tuple]] = {}  # {channel: [(level, its cue, last cue it tracks into), ...]}
        if after_a_round:
            layers = {ui: [(level, None, float("inf"))] for ui, level in self.tracked(self.cues[-1].no).items()}
        for c in self.cues:
            if c.no <= k:
                if self.releases(c):
                    layers = {}
                for p in c._kids:
                    for ui, v in p.values.items():
                        layers.setdefault(ui, []).append((v.level, c.no, p.last_cue))
        out = {}
        for ui, entries in layers.items():
            # When a tracking distance ends, the value before it comes back.
            seen = [level for level, own, last in entries if own == k or last >= k]
            if seen:
                out[ui] = seen[-1]
        return out

    def start(self, cue: Cue | None, gone_round=False):
        self.running, self.current = cue is not None, cue or self.current
        self.gone_round = self.running and (gone_round or self.gone_round)

    @property
    def switches_off(self):
        """A trigger on the OffCue also takes the place of Wrap Around."""
        return self._kids[0].trigger != "Go"

    def ends(self, cue: Cue):
        """Whether it does not go on after this cue."""
        return cue is self.cues[-1] and (self._props["wraparound"] == "No" or self.switches_off)


class Executor(Playable, Handle):
    kind = "Executor"
    target: Handle | None = None

    @property
    def name(self):
        """An executor has no name of its own."""
        return self.target.name if self.target else ""

    @name.setter
    def name(self, value):
        """Setting it is ignored, as on the console."""

    def GetAssignedObj(self):
        return self.target

    def HasActivePlayback(self):
        return isinstance(self.target, Sequence) and self.target.seen_running


class Variables(Handle):
    kind = "Variables"

    def __init__(self, show, name):
        super().__init__(show, name=name)
        self.data: dict[str, object] = {}


# ---- users -------------------------------------------------------------------


class Environment(Handle):
    kind = "Environment"

    def __init__(self, show, name):
        super().__init__(show, name=name)
        self.programmer: dict[int, Value] = {}
        self.selection: list[int] = []

    @property
    def values(self) -> dict[int, Value]:
        """What ProgrammerPart() holds. Whether it is only this user's is a guess."""
        return self.programmer


class Profile(Handle):
    kind = "UserProfile"

    def __init__(self, show, name):
        super().__init__(show, name=name)
        self.normal, self.preview = Environment(show, "Normal"), Environment(show, "Preview")
        self.in_preview = False
        self._props = {"framereadout": "Seconds", "timedisplayformat": "10d11h23m45"}
        self.vars = Variables(show, "UserVars")
        self.StorePreferences = Handle(show, name="StorePreferences")
        self.StorePreferences._props = {"storelook": "No", "trackingshield": "Off", "storesource": "Programmer",
                                        "channelfilter": "Active", "cueonly": "Off"}
        self.selected_sequence: Sequence | None = None


class User(Handle):
    """A person (or the agent) at a station."""

    kind = "User"

    def __init__(self, show, name, profile):
        super().__init__(show, name=name)
        self.profile = profile
        self._props = {"profile": profile}

    @property
    def env(self) -> Environment:
        if not self.profile.in_preview:
            return self.profile.normal
        return self._show.shared_preview if self._show.quirks.shared_preview else self.profile.preview

    def cmd(self, text: str) -> str:
        with self._show.lock:
            return self._show.command(self, text)

    @property
    def live(self) -> dict[tuple, float]:
        """The live programmer as {(fid, attribute): level}."""
        return self._show.named(self.profile.normal.programmer)

    @property
    def previewed(self) -> dict[tuple, float]:
        env = self._show.shared_preview if self._show.quirks.shared_preview else self.profile.preview
        return self._show.named(env.programmer)


# ---- the show ----------------------------------------------------------------


class CommandError(Exception):
    """Text that the command line answers instead of OK."""


class Show:
    def __init__(self):
        self.lock = threading.RLock()
        self.quirks = Quirks()
        self.fixtures: list[Fixture] = []
        self.channels: list[tuple[Fixture, str]] = []
        self.pool = Handle(self, 1, "Default")
        self.pool.Sequences = Handle(self, 6, "Sequences", self.pool)
        self.pool.Groups = Handle(self, 5, "Groups", self.pool)
        self.pool.Macros = Handle(self, 7, "Macros", self.pool)
        self.pool.PresetPools = Handle(self, 4, "PresetPools", self.pool)
        self.pool.Pages = Handle(self, 9, "Pages", self.pool)
        for no, name in ((1, "Dimmer"), (2, "Position"), (4, "Color"), (21, "All 1")):
            self.pool.PresetPools._kids.append(Handle(self, no, name, self.pool.PresetPools))
        self.global_vars = Variables(self, "GlobalVars")
        self.shared_preview = Environment(self, "Preview")
        self.users: list[User] = []
        self.station: User | None = None  # the user of the station that runs the plugin
        self.socket = Handle(self, name="MANetSocket")
        self.socket._props = {"showfile": "tour_2026", "hostname": "FOH-2", "session": "Tour", "status": "Connected"}

        self.commands: list[tuple[str, str, str]] = []  # (user, environment, text)
        self.stage_changes: list[str] = []
        self.popups: list[str] = []
        self.oops: list[tuple[str, str]] = []  # the undo group of each command of the plugin, "" for none
        self.open_undo: list[Handle] = []
        self.messages: list[str] = []
        self._stage: dict[int, float] = {}
        self._after: list[tuple[str, Callable]] = []  # see after()
        self._answers: list[tuple[str, str]] = []  # see answer()

    # -- things that go wrong --

    def after(self, pattern: str, action: Callable):
        """Do something once, right after the station of the plugin ran a matching command."""
        self._after.append((pattern, action))

    def answer(self, pattern: str, text: str):
        """Do not run matching commands of that station, but answer this."""
        self._answers.append((pattern, text))

    def time_text(self, seconds: float) -> str:
        """A time as it looks for the user of the station."""
        settings = self.station.profile._props
        frames = re.search(r"\d+", settings["framereadout"])
        style = settings["timedisplayformat"]
        return time_text(seconds, int(frames[0]) if frames else 0, "h" in style, style.startswith("10"))

    # -- building a show --

    def add_fixture(self, fid, name=None, attributes=ATTRIBUTES, cells=0, cell_attributes=COLORS, parent=None):
        """cells: how many; or a list like [2, 2] for two cells that have two cells each.
        parent: the grouping fixture that it is in."""
        main = self._add(Fixture(self, len(self.fixtures), fid, name or f"Spot {fid}", attributes, f"1.{fid:03d}", parent))
        for c, inner in enumerate(cells if isinstance(cells, list) else [0] * cells, 1):
            cell = self._add(Fixture(self, len(self.fixtures), None, f"Cell {c}", () if inner else cell_attributes, parent=main, no=c))
            for d in range(1, inner + 1):
                self._add(Fixture(self, len(self.fixtures), None, f"Cell {c}.{d}", cell_attributes, parent=cell, no=d))
        return main

    def _add(self, f: Fixture) -> Fixture:
        self.fixtures.append(f)
        for a in f.attributes:
            f.channels.append(len(self.channels))
            self.channels.append((f, a))
        return f

    def add_group(self, no, name, fids):
        g = Handle(self, no, name, self.pool.Groups)
        g.kind, g.fids = "Group", fids
        self.pool.Groups._kids.append(g)

    def add_preset(self, ref, name, values, fixtures=None) -> Preset:
        pool_no, no = map(int, ref.split("."))
        pool = next(p for p in self.pool.PresetPools._kids if p.no == pool_no)
        p = Preset(self, no, name, pool, values, fixtures)
        pool._kids.append(p)
        return p

    def add_sequence(self, no, name="") -> Sequence:
        s = Sequence(self, no, name or f"Sequence {no}", self.pool.Sequences)
        self.pool.Sequences._kids.append(s)
        self.pool.Sequences._kids.sort(key=lambda q: q.no)
        return s

    def share(self, no, other) -> Sequence:
        """A new sequence with the same cues as another one. Settings and playback are its own."""
        s = self.add_sequence(no)
        s._kids = self.sequence(other)._kids
        return s

    def add_user(self, name, profile=None) -> User:
        p = next((u.profile for u in self.users if u.profile.name == (profile or name)), None)
        u = User(self, name, p or Profile(self, profile or name))
        self.users.append(u)
        return u

    def update_preset(self, ref, values):
        """Somebody changes a preset. Every cue that uses it follows."""
        pool_no, no = map(int, ref.split("."))
        preset = next(p for pool in self.pool.PresetPools._kids if pool.no == pool_no for p in pool._kids if p.no == no)
        preset.values = values
        for part in (p for s in self.pool.Sequences._kids for c in s.cues for p in c._kids):
            for ui, v in part.values.items():
                if v.preset is preset:
                    v.level = float(values[self.channels[ui][1]])
        self.note_stage(f"preset {ref}")

    # -- looking at a show --

    def sequence(self, no) -> Sequence | None:
        return next((s for s in self.pool.Sequences._kids if s.no == no), None)

    def fixture(self, ref) -> Fixture | None:
        """201 or "201.3" """
        return next((f for f in self.fixtures if str(f.ref) == str(ref)), None)

    def ui(self, fid, attribute) -> int:
        f = self.fixture(fid)
        return f.channels[f.attributes.index(attribute)]

    def named(self, rows: dict[int, Value]) -> dict[tuple, float]:
        """{(fid, attribute): level}, with the levels of all steps for a phaser."""
        return {(self.channels[ui][0].ref, self.channels[ui][1]): v.shown for ui, v in rows.items()}

    def cue_values(self, seq, cue, part=0) -> dict[tuple, float] | None:
        """{(fid, attribute): level} that is stored in a cue part, None when there is no such part."""
        s = self.sequence(seq)
        c = s and s.cue(cue)
        p = c and c.part(part)
        return self.named(p.values) if p else None

    def cue_links(self, seq, cue) -> set[str]:
        values = self.sequence(seq).cue(cue).part(0).values.values()
        return {f"{v.preset._parent.no}.{v.preset.no}" if v.preset else "" for v in values}

    def stage(self) -> dict[int, float]:
        out: dict[int, float] = {}
        for s in self.pool.Sequences._kids:
            if s.running and s.current:
                out.update({ui: v * s.fader / 100 for ui, v in s.tracked(s.current.no, s.gone_round).items()})
        for profile in {id(u.profile): u.profile for u in self.users}.values():
            out.update({ui: v.level for ui, v in profile.normal.programmer.items()})
        return out

    def note_stage(self, why):
        now = self.stage()
        if now != self._stage:
            self.stage_changes.append(why)
            self._stage = now

    def frame(self):
        """What the console does between two frames."""
        for s in self.pool.Sequences._kids:
            s.seen_running = s.running

    # -- the command line --

    def command(self, user: User, text: str) -> str:
        self.commands.append((user.name, user.env.name, text))
        mine = user is self.station
        known = {**self.global_vars.data, **user.profile.vars.data}
        try:
            fixed = next((a for p, a in self._answers if mine and re.search(p, text)), None)
            # The trap: $name is a variable, also inside quotes.
            typed = re.sub(r"\$(\w+)", lambda m: str(known.get(m[1], "")), text.strip())
            answer = fixed or self._run(user, typed) or "OK"
        except CommandError as e:
            answer = str(e)
        self.note_stage(f"{user.name}: {text}")
        for hook in [h for h in self._after if mine and re.search(h[0], text)]:
            self._after.remove(hook)
            hook[1]()
        return answer

    def sent(self, pattern: str = "", user: User | None = None) -> list[str]:
        """Commands that were sent from a station (by default the one of the plugin)."""
        name = (user or self.station).name
        return [text for who, _, text in self.commands if who == name and re.search(pattern, text)]

    def _options(self, text):
        """Splits off the options: Store X /Merge /CueOnly "On" -> (Store X, {merge: "", cueonly: On})"""
        options = {k.lower(): v for k, v in re.findall(r'\s/(\w+)(?:\s+"([^"]*)")?', text)}
        known = {"programmer", "active", "merge", "overwrite", "noconfirmation", "nc", "cueonly",
                 "copycuesource", "copycuedestination"}
        if set(options) - known:
            raise CommandError("Syntax Error")
        rest = re.sub(r'\s/(\w+)(?:\s+"([^"]*)")?', "", text).strip()
        return rest, options

    def _asks(self, text, options):
        """Without /NoConfirmation the console opens a window and waits for somebody."""
        if "noconfirmation" not in options and "nc" not in options:
            self.popups.append(text)
            raise CommandError("Canceled")

    def _run(self, user: User, text: str):
        env, low = user.env, text.lower()
        if low in ("preview on", "preview off"):
            return self._preview(user, low == "preview on")
        if low == "clearall":
            if not self.quirks.clear_fails:
                env.programmer.clear()
            env.selection = []
            return None
        if low == "clearselection":
            env.selection = []
            return None
        if low == "clearactive":
            for v in env.programmer.values():
                v.active = False
            return None
        if m := re.fullmatch(r'setglobalvariable "(\w+)" "([^"]*)"', text, re.I):
            self.global_vars.data[m[1]] = m[2]
            return None

        body, options = self._options(text)
        word, _, rest = body.partition(" ")
        word = word.lower()
        if word in ("fixture", "group"):
            return self._select_and_set(env, body)
        if word == "+" and rest.lower().startswith(("fixture ", "group ")):
            return self._select_and_set(env, rest, add=not self.quirks.plus_replaces)
        if word == "at":
            return self._at(env, rest, None)
        if word == "attribute":
            m = re.fullmatch(r'"([^"]+)" at (.+)', rest, re.I)
            if not m:
                raise CommandError("Syntax Error")
            return self._at(env, m[2], m[1])
        if word == "off" and rest.lower().startswith("attribute "):
            names = {n.lower() for n in re.findall(r'"([^"]+)"', rest)}
            for ui in list(env.programmer):
                f, a = self.channels[ui]
                if a.lower() in names and (not env.selection or f.index in env.selection):
                    del env.programmer[ui]
            return None
        if word == "store":
            return self._store(user, rest, options, text)
        if word == "delete":
            return self._delete(user, rest, options, text)
        if word == "copy":
            return self._copy(user, rest, options, text)
        if word == "set":
            return self._set(rest)
        if word == "label":
            return self._label(rest)
        if word == "assign":
            return self._assign(rest, options, text)
        if word in ("go+", "go-", "off", "top", "pause", "toggle", "on", "flash", "goto"):
            return self._play(word, rest)
        raise CommandError("Syntax Error")

    def _preview(self, user: User, on: bool):
        if self.quirks.preview_stuck == ("on" if on else "off"):
            return
        entering = on and not user.profile.in_preview
        user.profile.in_preview = on
        if entering and self.quirks.transfer_programmer:
            for ui, v in user.profile.normal.programmer.items():
                user.env.programmer[ui] = replace(v, active=True)

    # -- selection and values --

    def _resolve_selection(self, text) -> list[int]:
        """Patch indices for 'Fixture 1 Thru 5 + 7' or 'Group 3 + Group "All"'."""
        out: list[int] = []
        kind = "fixture"
        for i, piece in enumerate(re.split(r"\s([+-])\s", " + " + text)[1:]):
            if i % 2 == 0:
                op = piece
                continue
            m = re.fullmatch(r'(?:(fixture|group)\s+)?(?:"([^"]+)"|([\d.]+)(?:\s+(thru)(?:\s+([\d.]+))?)?)', piece.strip(), re.I)
            if not m:
                raise CommandError("Syntax Error")
            kind = (m[1] or kind).lower()
            name, first, last = m[2], m[3], m[5] if m[4] else m[3]
            found: list[int] = []
            if kind == "group":
                for g in self.pool.Groups._kids:
                    if (name and g.name.lower() == name.lower()) or (first and int(first) <= g.no <= int(last or 9999)):
                        found += [self.fixture(fid).index for fid in g.fids]
            elif name:
                found = [f.index for f in self.fixtures if f.name.lower() == name.lower()]
            elif "." in first:
                low, high = (tuple(map(int, x.split("."))) for x in (first, last or "1000000000.0"))
                found = [f.index for f in self.fixtures if f.is_cell and low <= tuple(map(int, f.ref.split("."))) <= high]
            else:
                high = int(last) if last else 10**9
                found = [f.index for f in self.fixtures if not f.is_cell and int(first) <= f.fid <= high]
            if not found:
                raise CommandError("Object not found")
            out = [i for i in out if i not in found] if op == "-" else out + [i for i in found if i not in out]
        return out

    def _select_and_set(self, env, body, add=False):
        m = re.fullmatch(r"(.+?)\s+at\s+(.+)", body, re.I)
        found = self._resolve_selection(m[1] if m else body)
        if len({self.fixtures[i].is_cell for i in found}) > 1:
            raise CommandError("Object not found")
        # The trap: with active values in the programmer, a selection replaces the one before.
        if not add and any(v.active for v in env.programmer.values()):
            env.selection = []
        env.selection = env.selection + [i for i in found if i not in env.selection]
        if m:
            self._at(env, m[2], None)

    def _with_cells(self, selection):
        """The selected fixtures and everything in them. Only the fixture itself is listed as selected."""
        chosen = [self.fixtures[i] for i in selection]
        return [*selection, *(f.index for f in self.fixtures if f not in chosen and any(a in chosen for a in f.above))]

    def _at(self, env, target, attribute):
        target = target.strip()
        if m := re.fullmatch(r"preset (\d+)\.(\d+)", target, re.I):
            # OK even when the preset does not exist or nothing is selected.
            for pool in self.pool.PresetPools._kids:
                for p in pool._kids:
                    if (pool.no, p.no) == (int(m[1]), int(m[2])):
                        self._apply_preset(env, p)
            return
        m = re.fullmatch(r"(?:absolute percent )?(full|zero|\d+(?:\.\d+)?)", target, re.I)
        if not m:
            raise CommandError("Syntax Error")
        level = {"full": 100.0, "zero": 0.0}.get(m[1].lower())
        level = float(m[1]) if level is None else level
        attribute = attribute or "Dimmer"
        if attribute.lower() not in [a.lower() for a in ATTRIBUTES]:
            raise CommandError("Object not found")
        for i in self._with_cells(env.selection):
            f = self.fixtures[i]
            for ui, a in zip(f.channels, f.attributes):
                if a.lower() == attribute.lower():
                    self._by_hand(env, ui, level)
                elif attribute in COLORS and a in COLORS and ui not in env.programmer:
                    env.programmer[ui] = Value(100.0)  # one colour switches the whole mix on

    def _by_hand(self, env, ui, level):
        """Traps: the preset stays visible on the value, and of a phaser only the first step changes."""
        old = env.programmer.get(ui) or Value(level)
        env.programmer[ui] = Value(level, old.preset, True, (level, *old.steps[1:]) if old.steps else (), by_hand=True)

    def _apply_preset(self, env, preset: Preset):
        for i in self._with_cells(env.selection):
            f = self.fixtures[i]
            if preset.fixtures is not None and f.owner.fid not in preset.fixtures:
                continue
            for ui, a in zip(f.channels, f.attributes):
                if a in preset.values:
                    v = preset.values[a]
                    steps = tuple(map(float, v)) if isinstance(v, tuple) else ()
                    env.programmer[ui] = Value(steps[0] if steps else float(v), preset, steps=steps)

    # -- cues --

    CUE = r"sequence (\d+) cue (\d+(?:\.\d{1,3})?)(?: part (\d+))?"

    def _cue_address(self, text):
        m = re.fullmatch(self.CUE, text, re.I)
        if not m:
            raise CommandError("Syntax Error")
        return int(m[1]), round(float(m[2]) * 1000), int(m[3]) if m[3] else None

    def _store(self, user, rest, options, text):
        self._asks(text, options)
        if m := re.fullmatch(r"macro (\d+)(?:\.(\d+))?", rest, re.I):
            macro = next((q for q in self.pool.Macros._kids if q.no == int(m[1])), None)
            if not macro:
                macro = Handle(self, int(m[1]), "", self.pool.Macros)
                macro.kind = "Macro"
                self.pool.Macros._kids.append(macro)
            if m[2]:
                line = Handle(self, int(m[2]), "", macro)
                line.kind, line._props = "MacroLine", {"command": ""}
                macro._kids.append(line)
            return
        if re.fullmatch(r"preset \d+\.\d+", rest, re.I):
            return self._store_preset(user, rest, options)
        no, k, part_no = self._cue_address(rest)
        if "merge" in options and "overwrite" in options:
            raise CommandError("Syntax Error")
        env, rows = user.env, self._to_store(user, options)
        cue_only = options.get("cueonly", self._preference(user, "cueonly"))
        if cue_only not in ("Off", "On", "OnDefaultNew", "DimmerOnly", "DimmerOnlyDefaultNew"):
            raise CommandError("Syntax Error")

        seq = self.sequence(no) or self.add_sequence(no)
        if seq._locked:
            raise CommandError("Cannot Create Object")
        behind = next((c for c in seq.cues if c.no > k), None)
        before = seq.tracked(behind.no) if behind else {}
        looks = self._looks_at_breaks(seq, k)
        cue = seq.cue(k / 1000)
        if not cue:
            cue = seq.add_cue(k / 1000)
            presets = {v.preset.name for v in rows.values() if v.preset}
            cue.part(0).name = f"[{presets.pop()}]" if len(presets) == 1 else ""
            exists = False
        else:
            exists = cue.part(part_no or 0) is not None
        part = cue.part(part_no or 0) or cue.add_part(part_no)
        if exists and "merge" not in options and "overwrite" not in options:
            self.popups.append("store mode not given: " + text)
        removed = set(part.values) - set(rows) if "overwrite" in options else set()
        if "overwrite" in options:
            part.values = {}
        part.values.update(rows)
        if not cue.allow_duplicates:
            for other in cue._kids:
                if other is not part:
                    other.values = {ui: v for ui, v in other.values.items() if ui not in rows}
        if cue_only.startswith("On") and behind:
            for ui in [*rows, *(removed if self.quirks.cue_only_keeps_removed else ())]:
                level = before.get(ui)
                if level is None and cue_only == "OnDefaultNew" and self.quirks.cue_only_keeps_new:
                    level = DEFAULTS[self.channels[ui][1]]
                if level is not None and not any(ui in p.values for p in behind._kids):
                    behind.part(0).values[ui] = Value(level, None, False)
        if self.quirks.breaks_hold:
            self._hold(seq, looks)
        # The trap: from now on these values are in the programmer, but not active.
        for ui, v in env.programmer.items():
            v.active = v.active and ui not in rows

    def _store_preset(self, user, ref, options):
        rows = self._to_store(user, options)
        values = {self.channels[ui][1]: v.level for ui, v in rows.items()}
        if not self._find(ref):
            self.add_preset(ref.split(" ")[1], "", values, [self.channels[ui][0].owner.fid for ui in rows])
        elif "merge" in options:
            self.update_preset(ref.split(" ")[1], values)
        else:
            raise CommandError("Canceled")

    def _preference(self, user, name):
        return user.profile.StorePreferences._props[name]

    def _to_store(self, user, options) -> dict[int, Value]:
        """What a Store takes. The traps: the settings of the user count unless an option says otherwise."""
        env = user.env
        if self.quirks.store_nothing:
            return {}
        if "programmer" not in options and self._preference(user, "storesource") == "Output":
            return {ui: Value(level, None, False) for ui, level in self.stage().items()}
        take = "Active" if "active" in options else self._preference(user, "channelfilter")
        chosen = {ui for i in self._with_cells(env.selection) for ui in self.fixtures[i].channels}
        rows = {ui: v.stored() for ui, v in env.programmer.items()
                if (v.active or take.startswith("All")) and (ui in chosen or "Selected" not in take)}
        if self.quirks.store_foreign:
            for other in self.users:
                if other.profile is not user.profile:
                    for ui, v in other.profile.normal.programmer.items():
                        rows.setdefault(ui, v.stored())
        return rows

    def _delete(self, user, rest, options, text):
        self._asks(text, options)
        if re.fullmatch(r"preset \d+\.\d+", rest, re.I) and (preset := self._find(rest)):
            preset._parent._kids.remove(preset)
            preset._valid = False
            for v in (v for s in self.pool.Sequences._kids for c in s.cues for p in c._kids for v in p.values.values()):
                v.preset = None if v.preset is preset else v.preset
            return
        no, k, part_no = self._cue_address(rest)
        seq = self.sequence(no)
        cue = seq and seq.cue(k / 1000)
        if not cue:
            raise CommandError("Object not found")
        if seq._locked:
            raise CommandError("Not possible at the moment")
        with self._next_cue_kept(user, seq, k):
            if part_no:
                part = cue.part(part_no)
                cue._kids.remove(part)
                part._valid = False
            else:
                seq._kids.remove(cue)
                cue._valid = False
                for s in self.pool.Sequences._kids:
                    if s.current is cue:
                        s.start(None)

    def _copy(self, user, rest, options, text):
        self._asks(text, options)
        source, _, target = rest.partition(" At ")
        no, k, _ = self._cue_address(source)
        to_no, to_k, _ = self._cue_address(target)
        from_cue = self.sequence(no) and self.sequence(no).cue(k / 1000)
        to_seq = self.sequence(to_no)
        if not from_cue or not to_seq or options.get("copycuesource") != "Content":
            raise CommandError("Object not found")
        existing = to_seq.cue(to_k / 1000)
        if existing and options.get("copycuedestination") != "Overwrite":
            self.popups.append("copy over an existing cue: " + text)
            raise CommandError("Canceled")
        with self._next_cue_kept(user, to_seq, to_k):
            cue = existing or to_seq.add_cue(to_k / 1000)
            keep = copy.copy(cue.part(0)) if existing and self.quirks.copy_keeps_props else None
            flags = self.quirks.copy_keeps_flags and not keep
            cue._kids = []
            for p in from_cue._kids:
                q = cue.add_part(p.no)
                q.name, q.times, q.command = p.name, dict(p.times), p.command
                q.tracking_distance = p.tracking_distance if flags else keep.tracking_distance if keep and p.no == 0 else ""
                q.values = {ui: replace(v, cooked=v.cooked and not self.quirks.copy_bakes) for ui, v in p.values.items()}
                if self.quirks.copy_drops and q.values:
                    q.values.pop(next(iter(q.values)))
                if keep and p.no == 0:
                    q.name, q.times, q.command = keep.name, dict(keep.times), keep.command
            if not keep:
                cue.trigger, cue.trigger_time = from_cue.trigger, from_cue.trigger_time
            if flags:
                cue.release, cue.breaks, cue.asserts = from_cue.release, from_cue.breaks, from_cue.asserts

    @contextmanager
    def _next_cue_kept(self, user, seq, k):
        """Quirk: with the store setting "Cue Only" the cue behind k gets what tracked into it before."""
        behind = next((c for c in seq.cues if c.no > k), None)
        before = seq.tracked(behind.no) if behind else {}
        looks = self._looks_at_breaks(seq, k)
        yield
        if self.quirks.breaks_hold == "all":
            self._hold(seq, looks)
        if behind and self.quirks.cue_only_always and self._preference(user, "cueonly") == "On":
            now = seq.tracked(behind.no)
            for ui, level in before.items():
                if now.get(ui) != level:
                    behind.part(0).values[ui] = Value(level, None, False)

    def _looks_at_breaks(self, seq, k) -> dict[int, dict[int, float]]:
        return {c.no: seq.tracked(c.no) for c in seq.cues if c.breaks and c.no > k}

    def _hold(self, seq, looks):
        """Cues with a tracking break get the old values, so that they look as before."""
        for c in seq.cues:
            old, now = looks.get(c.no), seq.tracked(c.no)
            for ui in {**old, **now} if old is not None else ():
                attribute = self.channels[ui][1]
                if old.get(ui) == now.get(ui) or (c.break_filter is not None and attribute not in c.break_filter):
                    continue
                if ui in old or self.quirks.cue_only_keeps_new:
                    c.part(0).values[ui] = Value(old.get(ui, DEFAULTS[attribute]), None, False)

    def _set(self, rest):
        m = re.fullmatch(r'(.+?) property "(\w+)" "([^"]*)"', rest, re.I)
        if not m:
            raise CommandError("Syntax Error")
        no, k, part_no = self._cue_address(m[1])
        seq = self.sequence(no)
        cue = seq and seq.cue(k / 1000)
        h = cue.part(part_no) if cue and part_no is not None else cue
        if not h:
            raise CommandError("Object not found")
        if not seq._locked and not self.quirks.ignore_set:  # otherwise it is silently ignored
            h.write(m[2], m[3])

    # -- labels, executors, playback --

    def _find(self, text):
        """Handle for an address like 'Sequence 5', 'Page 1.201' or 'Macro 3.1'."""
        if m := re.fullmatch(self.CUE, text, re.I):
            seq = self.sequence(int(m[1]))
            cue = seq and seq.cue(m[2])
            return cue.part(int(m[3])) if cue and m[3] else cue
        if m := re.fullmatch(r'(fixture|group) (.+)', text, re.I):
            try:
                found = self._resolve_selection(text)
            except CommandError:
                return None
            if m[1].lower() == "group":
                key = m[2].strip('"').lower()
                return next(g for g in self.pool.Groups._kids if key in (str(g.no), g.name.lower()))
            return self.fixtures[found[0]]
        if m := re.fullmatch(r"preset (\d+)\.(\d+)", text, re.I):
            pools = [p for p in self.pool.PresetPools._kids if p.no == int(m[1])]
            return next((q for p in pools for q in p._kids if q.no == int(m[2])), None)
        if m := re.fullmatch(r"""sequence (["'])(.+)\1""", text, re.I):
            return next((s for s in self.pool.Sequences._kids if s.name.lower() == m[2].lower()), None)
        m = re.fullmatch(r"(sequence|macro|page) (\d+)(?:\.(\d+))?", text, re.I)
        if not m:
            return None
        pool = {"sequence": self.pool.Sequences, "macro": self.pool.Macros, "page": self.pool.Pages}[m[1].lower()]
        h = next((q for q in pool._kids if q.no == int(m[2])), None)
        return next((q for q in h._kids if q.no == int(m[3])), None) if h and m[3] else h

    def _label(self, rest):
        m = re.fullmatch(r'(.+?) "([^"]*)"', rest)
        h = m and self._find(m[1])
        if not h:
            raise CommandError("Object not found")
        if self.quirks.ignore_set:
            return
        # The trap: labeling an executor renames the sequence that is on it.
        (h.target if isinstance(h, Executor) else h).name = m[2]

    def _assign(self, rest, options, text):
        source, _, target = rest.partition(" At ")
        m = re.fullmatch(r"page (\d+)\.(\d+)", target, re.I)
        h = self._find(source)
        if not m or not h:
            raise CommandError("Object not found")
        page = next((p for p in self.pool.Pages._kids if p.no == int(m[1])), None)
        if not page:
            page = Handle(self, int(m[1]), f"Page {m[1]}", self.pool.Pages)
            page.kind = "Page"
            self.pool.Pages._kids.append(page)
        e = next((q for q in page._kids if q.no == int(m[2])), None)
        if not e:
            e = Executor(self, int(m[2]), "", page)
            page._kids.append(e)
        elif e.target:
            self._asks(text, options)
        e.target = h

    def _play(self, word, rest):
        if word == "goto":
            no, k, _ = self._cue_address(rest)
            self.sequence(no).start(self.sequence(no).cue(k / 1000))
            return
        h = self._find(rest)
        seq = h.target if isinstance(h, Executor) else h
        if not isinstance(seq, Sequence):
            raise CommandError("Object not found")
        numbers = [c.no for c in seq.cues]
        at = numbers.index(seq.current.no) if seq.running else -1
        if word == "off":
            seq.start(None)
        elif word in ("go+", "on", "toggle", "flash"):
            if not seq.running or not seq.ends(seq.current):
                seq.start(seq.cues[(at + 1) % len(numbers)], gone_round=at + 1 == len(numbers))
            elif seq.switches_off:
                seq.start(None)
        elif word == "go-":
            seq.start(seq.cues[max(at - 1, 0)])
        elif word == "top":
            seq.start(seq.cues[0])


# ---- the Lua side ------------------------------------------------------------


class Console(Show):
    """A show plus the Lua functions of MA3, with the plugin loaded."""

    def __init__(self, folder: Path):
        super().__init__()
        self.lua = LUA.LuaRuntime(unpack_returned_tuples=True)
        self.global_vars.data["MCP_IPC_DIR"] = str(folder)
        self.calls: list = []  # running calls of the plugin, as coroutines
        self.on_frame: list[Callable] = []  # functions that run between two frames
        self.frames = 0
        self.now = 1000.0  # seconds since the console started
        self.ahead = 0  # seconds that the clock of the plugin is ahead of the real one
        self.seconds_per_read = 0.0  # how long the plugin needs to read one channel of the programmer
        self.seconds_per_look = 0.0  # and from one look at the clock to the next one, whatever it does
        self.reads = 0  # channels of the programmer that were read so far
        self.longest_frame = 0.0  # seconds, and the most channels that were read in one frame:
        self.most_reads = 0
        self._killed = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._install()
        self.load_plugin()

    def load_plugin(self):
        """Loads the plugin file (again). Its global state stays, as on the console."""
        self.Main, self.Cleanup = self.lua.execute(PLUGIN.read_text(encoding="utf-8"))

    def table(self, values):
        """A Lua table from a list or dict, also when they are nested."""
        def convert(v):
            return self.table(v) if isinstance(v, (list, dict)) else v
        if isinstance(values, dict):
            return self.lua.table_from({k: convert(v) for k, v in values.items()})
        return self.lua.table_from([convert(v) for v in values])

    # -- running the plugin --

    def call(self, argument=None):
        """Plugin "MCP Server" "<argument>" """
        with self.lock:
            self.calls.append(self.Main.coroutine(None, argument))
            self.step()

    def step(self):
        """One frame."""
        with self.lock:
            self.frames += 1
            self.frame()
            for hook in list(self.on_frame):
                hook()
            began, reads = self.now, self.reads
            for co in list(self.calls):
                try:
                    co.send(None)
                except StopIteration:
                    self.calls.remove(co)
                    self.Cleanup()
                if self._killed:
                    self._killed = False
                    self.calls.clear()
                    self.Cleanup()
                    break
            self.longest_frame = max(self.longest_frame, self.now - began)
            self.most_reads = max(self.most_reads, self.reads - reads)

    def kill(self):
        """The console ends the plugin in the middle, as it does when another show is loaded."""
        self._killed = True

    def run(self):
        """Keeps the console running in the background, much faster than the real one."""
        def loop():
            while not self._stop.is_set():
                self.step()
                time.sleep(0.0002)

        self._stop.clear()
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def freeze(self):
        """The console stops doing anything. run() goes on from here."""
        self._stop.set()
        if self._thread:
            self._thread.join()

    def wait(self, condition: Callable[[], object], seconds=5.0):
        end = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < end, "this never happened"
            time.sleep(0.001)

    # -- functions of MA3 --

    def _clock(self):
        self.now += self.seconds_per_look
        return self.now

    def _value_table(self, v: Value, ui=None, programmer=True):
        t = {i: {"absolute": level, "absolute_value": int(level * 167772.16)} for i, level in enumerate(v.steps or (v.level,), 1)}
        # Traps: after a store mask_individual stays, and perhaps also bit 64 of the phaser mask.
        phaser = 0 if not programmer else 64 if v.active else self.quirks.phaser_mask
        t |= {"mask_active_value": 2 if programmer and v.active else 0, "mask_active_phaser": phaser,
              "mask_individual": 64 if programmer else 0, "mask_cooked": 511 if v.cooked else 0}
        for i, preset in enumerate(v.step_presets, 1):
            t[i]["integrated"] = preset
        if v.preset:
            t["abs_preset"] = v.preset
        if v.relative:
            t["rel_preset"] = v.relative
            for i in range(1, len(v.steps or (0,)) + 1):
                t[i]["relative"] = float(v.relative.values["relative"])
        if ui is not None:
            t["ui_channel_index"] = ui
        return self.table(t)

    def _prog_phaser(self, ui, phaser_only):
        self.now += self.seconds_per_read
        self.reads += 1
        own = self.station.env.programmer.get(ui)
        others = [u.profile.normal.programmer[ui] for u in self.users
                  if u.profile is not self.station.profile and ui in u.profile.normal.programmer]
        order = {"": [own], "under": [own, *others], "over": [*others, own]}[self.quirks.leak]
        v = next((v for v in order if v), None)
        return self._value_table(v) if v else None

    def _preset_data(self, handle, phasers_only, by_fixtures):
        if self.quirks.values_unreadable or not handle._valid:
            return None
        programmer = isinstance(handle, Environment)
        return self.lua.table_from({ui: self._value_table(v, ui, programmer) for ui, v in handle.values.items()})

    def _object(self, address):
        """The console also knows T, Th and Thr."""
        if re.search(r"\b(page|executor)\b.*\d\s*(t|th|thr|thru|-)\s*(\d|$)", address, re.I):
            raise SystemExit("this hangs onPC 2.5.1 for good")
        return self._find(address)

    def _object_list(self, address):
        h = self._object(address)
        return self.table([h] if h else [])

    def _selection_next(self, index):
        s = self.station.env.selection
        i = s.index(index) + 1
        return s[i] if i < len(s) else None

    def _install(self):
        g = self.lua.globals()
        station = lambda: self.station  # noqa: E731

        def command(text, undo=None):
            assert undo is None or undo in self.open_undo, "undo group is closed"
            self.oops.append((undo.name if undo else "", text))
            return self.command(self.station, text)

        def create_undo(label):
            self.open_undo.append(Handle(self, name=label))
            return self.open_undo[-1]

        def set_var(variables, name, value):
            variables.data[name] = value
            return True

        def set_prog_phaser(ui, data):
            f, a = self.channels[ui]
            self.station.env.programmer[ui] = Value(float(data[1]["absolute"]))
            self.note_stage(f"SetProgPhaser {f.name} {a}")

        def attribute_index(name):
            names = [a.lower() for a in ATTRIBUTES]
            return names.index(name.lower()) if name.lower() in names else None

        def ui_channel_index(sf, attribute):
            f = self.fixtures[sf]
            name = ATTRIBUTES[attribute]
            return f.channels[f.attributes.index(name)] if name in f.attributes else None

        def rt_channels(sf, handles):
            out = []
            for ui in self.fixtures[sf].channels:
                h = Handle(self, ui)
                h._props = {"coarse": f"1.{ui + 1}"}
                out.append(h if handles else ui)
            return self.table(out)

        attributes = [Handle(self, i, a) for i, a in enumerate(ATTRIBUTES)]
        root = Handle(self, name="Root")
        root.MANetSocket = self.socket
        show_data = Handle(self, name="ShowData")
        show_data.Users = Handle(self, name="Users")
        show_data.Users._kids = self.users

        functions = {
            "fake_command": command, "CreateUndo": create_undo, "CloseUndo": self.open_undo.remove,
            "CurrentUser": station, "CurrentProfile": lambda: self.station.profile,
            "CurrentEnvironment": lambda: self.station.env,
            "DataPool": lambda: self.pool, "Root": lambda: root, "ShowData": lambda: show_data,
            "SelectedSequence": lambda: self.station.profile.selected_sequence,
            "GlobalVars": lambda: self.global_vars, "UserVars": lambda: self.station.profile.vars,
            "GetVar": lambda variables, name: variables.data.get(name), "SetVar": set_var,
            "GetSubfixtureCount": lambda: len(self.fixtures),
            "GetSubfixture": lambda i: self.fixtures[i] if 0 <= i < len(self.fixtures) else None,
            "GetUIChannelCount": lambda: len(self.channels),
            "GetUIChannel": lambda ui: self.table({"sf_index": self.channels[ui][0].index}),
            "GetUIChannels": lambda sf, handles: self.table(self.fixtures[sf].channels),
            "GetUIChannelIndex": ui_channel_index, "GetAttributeIndex": attribute_index,
            "GetAttributeByUIChannel": lambda ui: attributes[ATTRIBUTES.index(self.channels[ui][1])],
            "GetProgPhaser": self._prog_phaser, "SetProgPhaser": set_prog_phaser,
            "GetPresetData": self._preset_data, "ProgrammerPart": lambda: self.station.env,
            "GetRTChannels": rt_channels, "GetRTChannel": lambda rt: self.table({"ui_index_first": rt}),
            "GetDMXValue": lambda address, universe, percent: self.stage().get(address - 1, 0) if universe == 1 else None,
            "GetDMXUniverse": lambda universe, percent: self.table({ui + 1: v for ui, v in self.stage().items()}),
            "ObjectList": self._object_list, "GetObject": self._object,
            "SelectionFirst": lambda: next(iter(self.station.env.selection), None), "SelectionNext": self._selection_next,
            "IsObjectValid": lambda h: h._valid, "NeedShowSave": lambda: True, "Time": self._clock,
            "HostType": lambda: "onPC", "Version": lambda: "2.5.1.0",
        }
        for name, f in functions.items():
            g[name] = f
        g["fake_ahead"] = lambda: self.ahead
        self.lua.execute("local time = os.time; os.time = function(t) if t then return time(t) end return time() + fake_ahead() end")
        g["fake_log"] = self.messages.append
        # Like the real ones: the first argument is a format, so a stray % raises an error.
        self.lua.execute("function Printf(format, ...) fake_log(string.format(format, ...)) end")
        self.lua.execute("""
            function Cmd(format, undo, ...)
                if type(undo) == "userdata" then return fake_command(string.format(format, ...), undo) end
                return fake_command(string.format(format, undo, ...))
            end
        """)
        self.lua.execute("Enums = { Roles = { Edit = 1, Display = 2 } }")
