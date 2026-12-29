"""A stand-in for grandMA3 onPC, so that the real plugin can be tested without a console.

It models what the plugin relies on: several users with their own profile, programmer and
Preview, selections, cues with parts and tracking, presets, groups, executors, playback, and
the stage output that results from all of it.

How it behaves was measured on a real onPC 2.5.1.0, with all the traps: a Store with an empty
programmer answers OK and writes an empty cue, a command for Pan also sets Tilt, a value of
one user takes the one of another user away for good, and a question for a cell that does not
exist freezes the console. Commands are parsed more strictly than there: the real console
answers OK to an option that it does not know. ``Quirks`` has faults to test the checks with.
"""

from __future__ import annotations

import os
import re
import struct
import threading
import time
import zlib
from base64 import b64encode
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from areas import AREAS
from lupa import lua54, lua55

PLUGIN = Path(__file__).resolve().parent.parent / "plugin" / "mcp_server.lua"
# onPC 2.5.1 comes with Lua 5.5, earlier versions with 5.4. MA3_LUA=5.4 runs the tests with that.
LUA = {"5.4": lua54, "5.5": lua55}[os.environ.get("MA3_LUA", "5.5")]

COLORS = ("ColorRGB_R", "ColorRGB_G", "ColorRGB_B")
XYZ = ("XYZ_X", "XYZ_Y", "XYZ_Z")
SPOT = ("Dimmer", "Pan", "Tilt", *COLORS, "Zoom")  # what a fixture has unless a test says something else
ATTRIBUTES = (*SPOT, *XYZ, "Color1")  # MA3 works out Color1 by itself
DEFAULTS = {"Dimmer": 0.0, "Pan": 50.0, "Tilt": 50.0, **dict.fromkeys(COLORS, 100.0), "Zoom": 50.0, **dict.fromkeys(XYZ, 50.0)}
# A command for one attribute of an activation group activates all of them. Of the groups in one
# deactivation group, a fixture can only use one at a time.
ACTIVATION = {"Pan": "PanTilt", "Tilt": "PanTilt", **dict.fromkeys(COLORS, "ColorRGB"), **dict.fromkeys(XYZ, "XYZ")}
DEACTIVATION = {"PanTilt": "Position", "XYZ": "Position", "ColorRGB": "Color"}
DEGREES = 540  # the range of Pan and Tilt. Without "Percent" the console takes a number for degrees.

TIMES = {"cueinfade": "CueInFade", "cueoutfade": "CueOutFade", "cueindelay": "CueInDelay",
         "cueoutdelay": "CueOutDelay", "snapdelay": "SnapDelay"}
FOLLOWS = ("cueoutfade", "cueoutdelay")  # these are the in times until they get one of their own

# The console keeps two values for a channel, an absolute and a relative one. In a table of values
# the absolute one of channel 12 has the key 12 and the relative one 12.5.
RELATIVE = 0.5
EDIT, DISPLAY = 1, 2  # the roles in which a property can be read
FAR = float("inf")


@dataclass
class Quirks:
    """Settings of a console that the plugin has to cope with, and faults to test its checks with."""

    transfer_programmer: bool = False  # Preview starts with a copy of the live programmer. A setting of the user.
    no_sources: bool = False  # the console does not tell what the output comes from
    preview_stuck: str = ""  # "on": Preview On does nothing; "off": Preview Off does nothing
    store_nothing: bool = False  # Store answers OK but saves no values
    leaves_zero: bool = False  # what a store takes out of a higher part leaves a 0 there. Happens on the console now and then
    remove_damages: bool = False  # what takes values out with At Remove also loses one in another part. Seen on the console too
    copy_drops: bool = False  # Copy loses a value
    copy_bakes: bool = False  # Copy turns the values of a recipe into plain ones
    ignore_set: str = ""  # changes nothing: "command" only the Set command, "always" also Handle:Set
    clear_fails: bool = False  # ClearAll answers OK but clears nothing
    plus_replaces: bool = False  # "+ Fixture 5" starts a new selection instead of adding to it
    values_unreadable: bool = False  # GetPresetData returns nothing


@dataclass
class Value:
    """The absolute or the relative value of a channel, in a programmer or in a cue."""

    level: float
    preset: "Preset | None" = None
    active: bool = True
    steps: tuple = ()  # the levels of a phaser; empty for a fixed value
    by_hand: bool = False  # changed after the preset was applied. The link still shows until the store.
    cooked: bool = False  # made by a recipe
    step_presets: tuple = ()  # a phaser can have another preset in each step
    release: bool = False  # ends what tracks in from earlier cues
    remove: bool = False  # a store takes the channel out of the cue
    more: dict = field(default_factory=dict)  # speed, phase, fade ... and in "steps" the shape of each step

    @property
    def shown(self):
        return "release" if self.release else self.steps or self.level

    def stored(self) -> "Value":
        """What a store makes of a programmer value."""
        return Value(self.level, None if self.by_hand else self.preset, False, self.steps, step_presets=self.step_presets,
                     release=self.release, remove=self.remove, more=self.more)


def same_look(a: Value | None, b: Value | None) -> bool:
    return (a and a.shown) == (b and b.shown)


def same_value(a: Value | None, b: Value | None) -> bool:
    """For the console the same number with another preset, or without one, is another value."""
    return same_look(a, b) and (a and (a.preset, a.step_presets)) == (b and (b.preset, b.step_presets))


def other_half(place):
    """The place of the relative value for the absolute one of a channel, and the other way round."""
    return int(place) if place % 1 else place + RELATIVE


def clean_name(text: str) -> str:
    """The characters that the console removes from a name."""
    return re.sub(r'[\\"$&*?,.;^{}|~]', "", text).strip()


def cue_number(k: int) -> str:
    """1500 -> "1.5" """
    return f"{k / 1000:.3f}".rstrip("0").rstrip(".")


class CommandError(Exception):
    """Text that the command line answers instead of OK."""


# ---- show objects ------------------------------------------------------------


class Handle:
    """What Lua gets as a userdata object."""

    kind = "Object"

    def __init__(self, show: "Show", no=None, name="", parent=None, kind=None):
        self._show, self.no, self.name, self._parent = show, no, name, parent
        self.kind = kind or self.kind
        self._kids: list[Handle] = []
        self._props: dict[str, object] = {}
        self._valid = True
        self._locked = False

    def GetClass(self):
        return self.kind

    def Addr(self):
        above = self._parent.Addr() + "." if self._parent is not None else ""
        return f"{above}{self.no if self.no is not None else self.name}"

    def ToAddr(self):
        return f"{self.kind} {self.no}"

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

    def _property(self, key: str):
        """A property as (raw value, text to edit, text to look at), or None. The key is in small letters."""
        if key == "name":
            return (self.name,) * 3
        if key == "no":
            return self.no, str(self.no), str(self.no)
        if key in self._props:
            v = self._props[key]
            return (v,) * 3 if isinstance(v, Handle) else (v, str(v), str(v))
        return None

    def Get(self, name, role=0):
        """The trap: a property that does not exist is not nil, there is no value at all."""
        found = self._property(name.lower())
        return () if found is None else found[role]

    def Set(self, name, value, *_):
        self._props[name.lower()] = value

    def _names(self):
        return ["Name", "No", *self._props]

    def PropertyCount(self):
        return len(self._names())

    def PropertyName(self, i):
        return self._names()[i]


class Fixture(Handle):
    """A fixture, a cell of one (which can have cells itself), or a fixture inside a grouping fixture."""

    def __init__(self, show, index, fid, name, attributes, patch="", parent=None, no=None):
        super().__init__(show, no if fid is None else fid, name, parent, "SubFixture" if fid is None else "Fixture")
        self.index = self.SubfixtureIndex = index
        self.fid, self.cid = fid, None
        self.patch = patch
        self.attributes = attributes
        self.channels: list[int] = []

    @property
    def is_cell(self):
        return self.fid is None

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

    def ToAddr(self):
        return f"Fixture {self.ref}"

    def reached(self, attribute) -> list[int]:
        """The channels that a command for this attribute sets: its own one, otherwise those of the
        cells in it, otherwise the one of what it is in."""
        def own(f):
            return [f.channels[f.attributes.index(attribute)]] if attribute in f.attributes else []

        def below(f):
            return [ui for child in f._kids for ui in own(child) or below(child)]

        return own(self) or below(self) or next(filter(None, map(own, self.above)), [])


class Preset(Handle):
    kind = "Preset"

    def __init__(self, show, no, name, parent, values, fixtures=None):
        super().__init__(show, no, name, parent)
        self.values = values  # {attribute: level, or the levels of a phaser}; "Pan relative" is the relative value of Pan
        self.fixtures = fixtures  # only for these fixture IDs, None = for all


class Mask(Handle):
    """A filter or a world. Assigned to a cue it is a tracking break."""

    def __init__(self, show, no, name, parent, kind, attributes=None, fids=None, dynamic=False):
        super().__init__(show, no, name, parent, kind)
        self.attributes, self.fids = attributes, fids  # None for all
        self._props = {"hasdynamicfilterrules": "Yes" if dynamic else "No"}
        self.dynamic = dynamic

    def covers(self, place) -> bool:
        f, attribute = self._show.channels[int(place)]
        return (self.attributes is None or attribute in self.attributes) and (
            self.fids is None or any(g.fid in self.fids for g in [f, *f.above]))

    def _property(self, key):
        if key == "attributes":
            rows = [{"name": a} for a in self.attributes or () if not self.dynamic]
            return (self._show.table(rows),) * 3
        if key == "selectiondata":
            return (self._show.table([{"sf_index": self._show.fixture(fid).index} for fid in self.fids or ()]),) * 3
        return super()._property(key)

    @property
    def text(self):
        """How a cue shows it."""
        return f"{self.kind} {self.no}" + (f" '{self.name}'" if self.name else "")


class Named(Handle):
    """A cue or a part. Without a name of its own it goes by the presets in it, or else by its number."""

    @property
    def name(self):
        return self.title or self.default_name

    @name.setter
    def name(self, value):
        self.own_name = value

    @property
    def title(self):
        return self.own_name or self.preset_names

    def _property(self, key):
        if key == "name":
            return self.name, self.name, self.default_name + (f" '{self.title}'" if self.title else "")
        return super()._property(key)

    def Set(self, name, value, *_):
        """A value that makes no sense is ignored without a word."""
        if self._show.quirks.ignore_set != "always" and not self.is_locked:
            self.write(name.lower(), str(value))


class Part(Named):
    kind = "Part"

    def __init__(self, show, no, parent):
        self.own_name = ""
        self.values: dict[float, Value] = {}
        super().__init__(show, no, "", parent)
        self.times: dict[str, float] = {}
        self.command = ""
        self.tracking_distance = ""  # "5": its values track until cue 5; "Δ+2": until 2 more than its own number

    @property
    def default_name(self):
        return f"Part {self.no}"

    @property
    def preset_names(self):
        """"[Full/Red]", and always as it is now."""
        linked = {(v.preset._parent.no, v.preset.no): v.preset.name for v in self.values.values() if v.preset}
        return f"[{'/'.join(linked[no] for no in sorted(linked))}]" if linked else ""

    def rename(self, value):
        """The trap: every name in brackets counts as one that the console made itself, so it goes. For a moment it is still there."""
        self.own_name = value
        if re.fullmatch(r"\[.*\]", value):
            self._show.next_frame.append(lambda: setattr(self, "own_name", "" if self.own_name == value else self.own_name))

    @property
    def is_locked(self):
        return self._parent.is_locked

    @property
    def distance(self) -> tuple[str, str] | None:
        m = re.fullmatch(r"\s*(Δ\s*\+?|\+)?\s*(\d+(?:\.\d+)?)\s*", self.tracking_distance)
        return m and ("Δ" if (m[1] or "").startswith("Δ") else "", m[2])

    @property
    def own_limit(self) -> float | None:
        """The number of the cue that its tracking distance names. One in front of its own cue does not count."""
        k = round(float(self.distance[1]) * 1000) + (self._parent.no if self.distance[0] else 0) if self.distance else 0
        return k if k >= self._parent.no else None

    @property
    def last_cue(self) -> float:
        """The number of the last cue that its values track into. When its own limit does not count, it ends with the part that ends first."""
        limits = [self.own_limit or FAR] if self.own_limit or not self.distance else [p.own_limit or FAR for p in self._parent._kids]
        return min(limits)

    def _property(self, key):
        if key in TIMES:
            v = self.times.get(key)
            if v is None and key in FOLLOWS:
                return ("CueTiming",) * 3
            v = float(v or 0)
            return v, f"{v:.2f}", f"{v:.2f}"
        if key == "command":
            return (self.command,) * 3
        if key == "part":
            return self.no, str(self.no), str(self.no)
        if key == "owndatapresent":
            return (True, "Yes", "Yes") if self.values else (False, "No", "No")
        if key == "duration":
            v = float((self.times.get("cueinfade") or 0) + (self.times.get("cueindelay") or 0))
            return v, f"{v:.2f}", f"{v:.2f}"
        if key == "trackingdistance":
            text = ("Δ +" if self.distance[0] else "  ") + self.distance[1] if self.distance else self.tracking_distance
            return (text,) * 3
        return super()._property(key)

    def write(self, key, value):
        if key == "name":
            self.rename(clean_name(value))
        elif key == "command":
            self.command = value
        elif key in TIMES and re.fullmatch(r"\d+(\.\d+)?", value):
            self.times[key] = float(value)
        elif key in FOLLOWS and value == "CueTiming":
            self.times.pop(key, None)
        elif key == "trackingdistance":
            before, self.tracking_distance = self.tracking_distance, value
            if value and not self.distance:
                self.tracking_distance = before

    def _names(self):
        return ["Name", "No", "Part", "Command", "OwnDataPresent", "Duration", "TrackingDistance", *TIMES.values()]


class Cue(Named):
    kind = "Cue"

    def __init__(self, show, no, parent, name=""):
        self._kids = []
        super().__init__(show, no, name, parent)
        self.trigger, self.trigger_time = "Go", 0.0
        self.release = False  # ends the tracking of everything before it
        self.breaks: Mask | None = None  # edits of earlier cues do not get past it, as far as this covers them
        self.asserts = ""
        self.allow_duplicates = False  # several parts may hold the same attribute
        self.note = ""

    @property
    def own_name(self):
        """That of its first part."""
        return self._kids[0].own_name if self._kids else self._builtin_name

    @own_name.setter
    def own_name(self, value):
        self._builtin_name = value

    @property
    def preset_names(self):
        return self._kids[0].preset_names if self._kids else ""

    @property
    def default_name(self):
        return f"Cue {cue_number(self.no)}"

    @property
    def is_locked(self):
        return self._locked or self._parent._locked

    def part(self, no) -> Part | None:
        return next((p for p in self._kids if p.no == no), None)

    def add_part(self, no) -> Part:
        p = Part(self._show, no, self)
        self._kids.append(p)
        self._kids.sort(key=lambda q: q.no)
        return p

    @property
    def own(self) -> dict[float, Value]:
        """Its own values. When several parts have the same channel, the last one counts."""
        return {place: v for p in self._kids for place, v in p.values.items()}

    @property
    def is_split(self) -> bool:
        """Whether one part has the absolute and another one the relative value of a channel."""
        return any(other_half(ui) in q.values for p in self._kids for q in self._kids if p is not q for ui in p.values)

    def _property(self, key):
        def flag(on, text="Yes"):
            return (on, text, text) if on else (on, "", "")

        if key == "trigtype":
            return (self.trigger,) * 3
        if key == "trigtime":
            return float(self.trigger_time), f"{self.trigger_time:.2f}", f"{self.trigger_time:.2f}"
        if key == "release":
            by_sequence = self in self._parent.cues[:1] and self._parent._props["releasefirstcue"] == "Yes"
            return self.release, "Yes" if self.release else "", "Yes" if self.release else "<Yes>" if by_sequence else ""
        if key == "break":
            return self.breaks or "", "", self.breaks.text if self.breaks else ""  # nothing to see for an edit
        if key == "assert":
            return flag(self.asserts, self.asserts)
        if key == "allowduplicates":
            return flag(self.allow_duplicates)
        if key == "note":
            return (self.note,) * 3
        return super()._property(key)

    def write(self, key, value):
        """Name and times belong to part 0. Here they are ignored."""
        if key == "trigtype" and value in ("Go", "Time", "Follow", "Sound", "BPM"):
            if self.trigger != value:
                self.trigger_time = 0.0  # changing the type resets the time
            self.trigger = value
        elif key == "trigtime":
            self.trigger_time = float(value)
        elif key in ("release", "allowduplicates"):
            if value not in ("Yes", ""):  # also for "No"
                raise CommandError("Illegal value")
            setattr(self, {"release": "release", "allowduplicates": "allow_duplicates"}[key], value == "Yes")
        elif key == "assert":
            if value not in ("Assert", "X-Assert", ""):
                raise CommandError("Illegal value")
            self.asserts = value
        elif key == "break" and value == "":  # only Assign sets one
            self.breaks = None
        elif key == "note":
            self.note = value

    def _names(self):
        return ["Name", "No", "TrigType", "TrigTime", "Release", "Break", "Assert", "AllowDuplicates", "Note"]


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

    def IsRunningPlayback(self):
        return self.is_running


class Sequence(Playable, Handle):
    kind = "Sequence"

    def __init__(self, show, no, name="", parent=None):
        super().__init__(show, no, name, parent)
        off, zero = Cue(show, 4294967295, self, "OffCue"), Cue(show, 0, self, "CueZero")
        off.release, off.tracking = True, "Yes"
        self._kids = [off, zero]  # another sequence can share this list: Assign Sequence 1 At Sequence 2
        self._props = {"priority": "LTP", "master": "100", "speed": "Speed1", "rate": "1.0", "wraparound": "Yes", "releasefirstcue": "Yes"}
        self.running, self.current = False, None
        self.gone_round = False  # it went from the last cue to the first one
        self.started = 0  # which one was started last counts more
        self.waiting: tuple | None = None  # what a command started shows up a frame later

    @property
    def is_running(self):
        return self.running

    @property
    def cues(self) -> list[Cue]:
        return self._kids[2:]

    @property
    def tracking(self) -> str:
        """Unlike the other settings this one belongs to the cues, so sequences that share them share it too."""
        return self._kids[0].tracking

    @tracking.setter
    def tracking(self, value):
        self._kids[0].tracking = value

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
            p.values[self._show.ui(fid, attribute)] = Value(0, None, False, release=True) if level == "release" else Value(level, preset, False)
        return c

    @property
    def CurrentCue(self):
        """The cue it is in, or was in: it stays after Off."""
        return self.current

    def _property(self, key):
        if key == "currentcue":
            return self.current, *[f"[{self.current.name}]" if self.current else ""] * 2
        if key == "tracking":
            return (self.tracking,) * 3
        return super()._property(key)

    def releases(self, cue: Cue) -> bool:
        """Whether nothing from before tracks into this cue."""
        first = cue is self.cues[0] and self._props["releasefirstcue"] == "Yes"
        return cue.release or first or self.tracking == "No"

    def look(self, k, after_a_round=False, plain=False, releases=False, own=True, part=None) -> dict[float, tuple[Value, Part]]:
        """What cue k looks like: {channel: (value, the part it comes from)}.
        plain: without tracking distances;  releases: a release that is still in force counts as a value;
        own: with what the cue has itself, not only what tracks into it;  part: as if there was only this one"""
        layers: dict[float, list[tuple]] = {}  # {channel: [(value, part, number of its cue, last cue it tracks into), ...]}
        nothing_ended = True  # no cue has released anything yet
        if after_a_round:
            layers = {ui: [(*found, None, FAR)] for ui, found in self.look(self.cues[-1].no).items()}
        for c in self.cues:
            if c.no <= k:
                if self.releases(c):
                    layers, nothing_ended = {}, False
                for p in c._kids if own or c.no < k else ():
                    for ui, v in p.values.items() if part in (None, p.no) else ():
                        layers.setdefault(ui, []).append((v, p, c.no, FAR if plain else p.last_cue))
        out = {}
        for ui, entries in layers.items():
            # When a tracking distance ends, the value before it comes back, but not one from the last round.
            entries = [e for e in entries if e[2] is not None] or entries
            seen = [(v, p) for v, p, no, last in entries if no == k or last >= k]
            if not seen and nothing_ended:  # The trap: when there is none, the one that was seen last stays.
                seen = [max(reversed(entries), key=lambda e: e[3])[:2]]
            if seen and (releases or not seen[-1][0].release):
                out[ui] = seen[-1]
        return out

    def tracked(self, k, after_a_round=False) -> dict[float, object]:
        """The same as {channel: level}."""
        return {ui: v.shown for ui, (v, _) in self.look(k, after_a_round).items()}

    def start(self, cue: Cue | None, gone_round=False):
        """Goes to a cue at once, None switches it off."""
        self.running, self.current = cue is not None, cue or self.current
        self.gone_round = self.running and (gone_round or self.gone_round)
        if cue:
            self._show.starts += 1
            self.started = self._show.starts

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

    @property
    def is_running(self):
        return isinstance(self.target, Sequence) and self.target.running


class Variables(Handle):
    kind = "Variables"

    def __init__(self, show, name):
        super().__init__(show, name=name)
        self.data: dict[str, object] = {}


# ---- users -------------------------------------------------------------------


class Environment(Handle):
    """The normal one, or Preview. Both have a programmer and a selection of their own."""

    kind = "UserEnvironment"

    def __init__(self, show, name, profile):
        super().__init__(show, name=name, parent=Handle(show, name="Environments", parent=profile, kind="Environments"))
        self.programmer: dict[float, Value] = {}
        self.times: dict[int, tuple[str, float]] = {}  # channels with a fade or a delay and no value
        self.selection: list[int] = []
        self.source = Handle(show, 1, "Programmer", self, "Programmer")

    def content(self):
        return {ui: replace(v) for ui, v in self.programmer.items()}, dict(self.times), list(self.selection)


class Profile(Handle):
    kind = "UserProfile"

    def __init__(self, show, name):
        super().__init__(show, name=name)
        self.normal, self.preview = Environment(show, "Normal", self), Environment(show, "Preview", self)
        self.in_preview = False
        self.vars = Variables(show, "UserVars")
        self.StorePreferences = Handle(show, name="StorePreferences")
        self.StorePreferences._props = {"storelook": "No", "trackingshield": "Off", "storesource": "Programmer",
                                        "channelfilter": "Active", "cueonly": "Off", "copycueonly": "Off"}
        self.selected_sequence: Sequence | None = None
        self.Views, self.Cameras = Handle(show, name="Views", parent=self), Handle(show, name="Cameras", parent=self)
        self.Cameras._kids = [PoolObject(show, i, name, self.Cameras, "Camera") for i, name in enumerate(("Auto", "Front", "FOH"), 1)]


class User(Handle):
    """A person (or the agent) at a station."""

    kind = "User"

    def __init__(self, show, name, profile):
        super().__init__(show, name=name)
        self.profile = profile
        self._props = {"profile": profile}
        self.undo: list[tuple | None] = []  # what Oops brings back, None for what is not modeled

    @property
    def env(self) -> Environment:
        return self.profile.preview if self.profile.in_preview else self.profile.normal

    def cmd(self, text: str) -> str:
        with self._show.lock:
            return self._show.command(self, text)

    @property
    def live(self) -> dict[tuple, float]:
        """The live programmer as {(fid, attribute): level}."""
        return self._show.named(self.profile.normal.programmer)

    @property
    def previewed(self) -> dict[tuple, float]:
        return self._show.named(self.profile.preview.programmer)


# ---- the screen --------------------------------------------------------------


class Screen(Handle):
    """
    One screen of the station that runs the plugin, and what the plugin looks for on it. The view
    on it is a dict of what matters: the name, and whether it shows the 3D window.
    """

    SIZE = {"Win3D": (1896, 936), "ScreenScroll": (1900, 760)}  # the 3D view of the plugin is higher than the screen at first

    def __init__(self, show, no):
        super().__init__(show, no, f"Display {no}", kind="Display")
        self.view = {"name": "Programming", "3d": False, "rows": 13}
        self.camera = None  # that the 3D window looks through

    def FindRecursive(self, name):
        if name not in self.SIZE or (name == "Win3D" and not self.view["3d"]):
            return None
        width, height = self.SIZE[name]
        h = Handle(self._show, name=name, parent=self, kind=name)
        height = height * self.view["rows"] // 13 if name == "Win3D" else height
        h._props = {"absrect": self._show.table({"x": 0, "y": 0, "w": width, "h": height}), "windowsettings": WindowSettings(self)}
        return h


class WindowSettings(Handle):
    def __init__(self, screen):
        super().__init__(screen._show, name="View3DSettings")
        self.screen = screen

    def Set(self, name, value, *_):
        assert name == "Camera"
        self.screen.camera = value


class PoolObject(Handle):
    """A view, a camera or an image."""

    def Set(self, name, value, *_):
        if name == "Name":
            self.name = value
        else:
            super().Set(name, value)

    def Import(self, folder, file):
        text = Path(folder, file).read_text(encoding="utf-8")
        self.view = {"name": re.search(r'<View Name="(.*?)"', text)[1], "3d": 'Name="Window3D"' in text, "rows": int(re.search(r' H="(\d+)"', text)[1])}
        widget = PoolObject(self._show, 1, "Window3D", self, "ViewWidget")
        widget.Set = lambda name, value, *_: self.view.update(rows=value) if name == "H" else None
        self._kids = [widget]
        return True

    def Export(self, folder, file):
        """The console writes a PNG as several blocks of base64, each of them complete."""
        data = self._props["filecontent"]
        blocks = "".join(f'<Block Base64="{b64encode(data[i:i + 1000]).decode()}"/>\n' for i in range(0, len(data), 1000))
        Path(folder, file).write_text(f"<GMA3>\n<UserImage>\n{blocks}</UserImage>\n</GMA3>\n")
        return True


def png(color, width=64, height=32) -> bytes:
    """A picture in one color."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\0" + bytes(color) * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@dataclass
class Shot:
    """What a picture showed: the stage as it is, or a cue in Preview."""

    at: float  # seconds
    cue: tuple[int, int] | None
    camera: str
    position: dict
    width: int
    flash: str


# ---- the show ----------------------------------------------------------------


@dataclass
class Edit:
    """One edit of a cue, for what the console does about the cues behind it. See Show._editing."""

    part: int | None = None  # the one that is edited, None for the cue as a whole
    cue_only: bool = False
    silent: bool = False  # the console writes nothing into other cues
    taken: set = field(default_factory=set)  # what a store took out of the part: overwritten, or another group of the fixture is used now


class Show:
    def __init__(self):
        self.lock = threading.RLock()
        self.quirks = Quirks()
        self.fixtures: list[Fixture] = []
        self.channels: list[tuple[Fixture, str]] = []
        self.pool = Handle(self, 1, "Default")
        for no, name in ((4, "PresetPools"), (5, "Groups"), (6, "Sequences"), (7, "Macros"), (9, "Pages"), (10, "Worlds"), (11, "Filters")):
            setattr(self.pool, name, Handle(self, no, name, self.pool))
        for no, name in ((1, "Dimmer"), (2, "Position"), (4, "Color"), (21, "All 1")):
            self.pool.PresetPools._kids.append(Handle(self, no, name, self.pool.PresetPools))
        # The trap: in Preview the console works with another data pool.
        self.preview_pool = Handle(self, 128, "Preview")
        for name in ("PresetPools", "Groups", "Sequences", "Worlds", "Filters"):
            setattr(self.preview_pool, name, Handle(self, 1, name, self.preview_pool))
        self.global_vars = Variables(self, "GlobalVars")
        self.users: list[User] = []
        self.station: User | None = None  # the user of the station that runs the plugin
        self.socket = Handle(self, name="MANetSocket")
        self.socket._props = {"showfile": "tour_2026", "hostname": "FOH-2", "session": "Tour", "status": "Connected"}
        self.add_mask("Filter", 1, "All")

        self.commands: list[tuple[str, str, str]] = []  # (user, environment, text)
        self.stage_changes: list[str] = []
        self.popups: list[str] = []
        self.frozen: list[str] = []  # questions that would have frozen the console for good
        self.oops: list[tuple[str, str]] = []  # the undo group of each command of the plugin, "" for none
        self.open_undo: list[Handle] = []
        self.messages: list[str] = []
        self.next_frame: list[Callable] = []  # what the console only does then
        self.screens = {1: Screen(self, 1)}  # of the station that runs the plugin
        self.images = Handle(self, 3, "Images")
        self.flash = Handle(self, name="Screenshot")  # the color that lies over the screen right after a picture
        self.flash._props = {"rgba": "00FFFF40"}
        self.previewed_cue: tuple[int, int] | None = None  # sequence and cue that the station has started in Preview
        self.shots: list[Shot] = []
        self.saves = 0  # how often the show was saved
        self.dead = False  # nothing that sequences play reaches the stage any more, see _copy
        self.starts = 0
        self._stage: dict[int, float] = {}
        self._before: list[tuple[str, Callable]] = []  # see before()
        self._after: list[tuple[str, Callable]] = []  # see after()
        self._answers: list[tuple[str, str]] = []  # see answer()

    # -- things that go wrong --

    def before(self, pattern: str, action: Callable):
        """Do something once, right before the station of the plugin runs a matching command, in the same frame."""
        self._before.append((pattern, action))

    def after(self, pattern: str, action: Callable):
        """The same right after it."""
        self._after.append((pattern, action))

    def answer(self, pattern: str, text: str):
        """Do not run matching commands of that station, but answer this."""
        self._answers.append((pattern, text))

    # -- building a show --

    def add_fixture(self, fid, name=None, attributes=SPOT, cells=0, cell_attributes=COLORS, parent=None):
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
        if f._parent:
            f._parent._kids.append(f)
        for a in f.attributes:
            f.channels.append(len(self.channels))
            self.channels.append((f, a))
        return f

    def add_group(self, no, name, fids):
        g = Handle(self, no, name, self.pool.Groups, "Group")
        g.fids = fids
        self.pool.Groups._kids.append(g)

    def add_mask(self, kind, no, name="", attributes=None, fids=None, dynamic=False) -> Mask:
        """A filter (attributes) or a world (fixture IDs), for a tracking break."""
        pool = self.pool.Worlds if kind == "World" else self.pool.Filters
        pool._kids.append(Mask(self, no, name, pool, kind, attributes, fids, dynamic))
        return pool._kids[-1]

    @property
    def everything(self) -> Mask:
        """Filter 1: a tracking break with it stops all edits."""
        return self.pool.Filters._kids[0]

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
        """A new sequence with the same cues as another one. The other settings and the playback are its own."""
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
        preset = self._find(f"Preset {ref}")
        preset.values = values
        for part in (p for s in self.pool.Sequences._kids for c in s.cues for p in c._kids):
            for ui, v in part.values.items():
                if v.preset is preset:
                    v.level = float(values[self.attribute(ui)])
        self.note_stage(f"preset {ref}")

    # -- looking at a show --

    def sequence(self, no) -> Sequence | None:
        return next((s for s in self.pool.Sequences._kids if s.no == no), None)

    def fixture(self, ref) -> Fixture | None:
        """201 or "201.3" """
        return next((f for f in self.fixtures if str(f.ref) == str(ref)), None)

    def ui(self, fid, attribute) -> float:
        """The key of a value in a table. "Pan relative" is the relative value of Pan."""
        f, (name, _, relative) = self.fixture(fid), attribute.partition(" ")
        return f.channels[f.attributes.index(name)] + (RELATIVE if relative else 0)

    def attribute(self, ui) -> str:
        """The other way round."""
        return self.channels[int(ui)][1] + (" relative" if ui % 1 else "")

    def named(self, rows: dict[float, Value]) -> dict[tuple, float]:
        """{(fid, attribute): level}, with the levels of all steps for a phaser."""
        return {(self.channels[int(ui)][0].ref, self.attribute(ui)): v.shown for ui, v in rows.items()}

    def cue_values(self, seq, cue, part=0) -> dict[tuple, float] | None:
        """{(fid, attribute): level} that is stored in a cue part, None when there is no such part."""
        s = self.sequence(seq)
        c = s and s.cue(cue)
        p = c and c.part(part)
        return self.named(p.values) if p else None

    def cue_presets(self, seq, cue) -> dict[tuple, str]:
        """Which preset each value in the first part of a cue follows, "" for none."""
        return {(self.channels[int(ui)][0].ref, self.attribute(ui)): f"{v.preset._parent.no}.{v.preset.no}" if v.preset else ""
                for ui, v in self.sequence(seq).cue(cue).part(0).values.items()}

    def cue_links(self, seq, cue) -> set[str]:
        return set(self.cue_presets(seq, cue).values())

    def environments(self, name="Normal") -> list[Environment]:
        """That of every user profile."""
        profiles = {id(u.profile): u.profile for u in self.users}.values()
        return [p.preview if name == "Preview" else p.normal for p in profiles]

    def output(self) -> dict[float, tuple[Handle, float]]:
        """What the output of each channel comes from: {channel: (programmer or cue part, level)}"""
        out: dict[float, tuple[Handle, float]] = {}

        def play(above):
            for s in sorted(self.pool.Sequences._kids, key=lambda s: s.started):
                if s.running and s.current and not self.dead and (s._props["priority"] == "Super") == above:
                    for ui, (v, part) in s.look(s.current.no, s.gone_round).items():
                        out[ui] = part, v.level * s.fader / 100

        play(False)
        for env in self.environments():
            out.update({ui: (env.source, v.level) for ui, v in env.programmer.items() if not v.release})
        play(True)
        return out

    def stage(self) -> dict[int, float]:
        """{channel: level}: the absolute and the relative value together."""
        sources, out = self.output(), {}
        for ui in {int(ui) for ui in sources}:
            absolute = sources[ui][1] if ui in sources else DEFAULTS[self.channels[ui][1]]
            out[ui] = absolute + (sources[ui + RELATIVE][1] if ui + RELATIVE in sources else 0)
        return out

    def note_stage(self, why):
        now = self.stage()
        if now != self._stage:
            self.stage_changes.append(why)
            self._stage = now

    def frame(self):
        """What the console does between two frames."""
        todo, self.next_frame = self.next_frame, []
        for action in todo:
            action()
        for s in self.pool.Sequences._kids:
            if s.waiting:
                (cue, gone_round, why), s.waiting = s.waiting, None
                if cue is None or cue._valid:
                    s.start(cue, gone_round)
                self.note_stage(why)

    # -- the command line --

    def command(self, user: User, text: str) -> str:
        mine = user is self.station
        for hook in [h for h in self._before if mine and re.search(h[0], text)]:
            self._before.remove(hook)
            hook[1]()
        self.commands.append((user.name, user.env.name, text))
        known = {**self.global_vars.data, **user.profile.vars.data}
        env, content = user.env, user.env.content()
        try:
            fixed = next((a for p, a in self._answers if mine and re.search(p, text)), None)
            # The trap: $name is a variable, also inside quotes.
            typed = re.sub(r"\$(\w+)", lambda m: str(known.get(m[1], "")), text.strip())
            answer = fixed or self._run(user, typed) or "OK"
        except CommandError as e:
            answer = str(e)
        if not text.lower().startswith("oops") and not (mine and self.open_undo):
            user.undo.append((env, content) if env.content() != content else None)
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
        known = {"programmer", "active", "merge", "overwrite", "remove", "noconfirmation", "nc", "cueonly",
                 "copycuesource", "copycuedestination", "trackingshield", "nooops", "screen", "xresolution"}.union(*(area.OPTIONS for area in AREAS))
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
                env.times.clear()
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
        for area in AREAS:
            if (answer := area.command(self, user, word, rest, options, text)) is not NotImplemented:
                return answer
        if word == "saveshow":
            self.saves += 1
            return None
        if word == "preview" or word == "view" or (word in ("store", "delete") and re.match(self.POOLED, rest, re.I)):
            return self._view(user, word, rest, options, text)
        if word == "oops":
            return self._oops(user, text, options)
        if word in ("fixture", "group"):
            return self._select_and_set(env, body)
        if word == "+" and rest.lower().startswith(("fixture ", "group ")):
            return self._select_and_set(env, rest, add=not self.quirks.plus_replaces)
        if word == "at":
            return self._at(env, rest, ["Dimmer"])
        if word == "attribute":
            m = re.fullmatch(r'("[^"]+"(?: \+ "[^"]+")*) at (.+)', rest, re.I)
            if not m:
                raise CommandError("Syntax Error")
            return self._at(env, m[2], self._attributes(m[1]), named=True)
        if word == "off" and rest.lower().startswith("attribute "):
            for ui in self._channels(env, self._attributes(rest)):
                for place in (ui, ui + RELATIVE):
                    env.programmer.pop(place, None)
                env.times.pop(ui, None)
            return None
        if word == "store":
            return self._store(user, rest, options, text)
        if word == "delete":
            return self._delete(rest, options, text)
        if word == "copy":
            return self._copy(user, rest, options, text)
        if word == "set":
            return self._set(rest)
        if word == "label":
            return self._label(rest)
        if word == "assign":
            return self._assign(rest, options, text)
        if word in ("go+", "go-", "off", "top", "pause", "toggle", "on", "flash", "goto"):
            return self._play(word, rest, f"{user.name}: {text}")
        raise CommandError("Syntax Error")

    POOLED = r"(view|camera|image 3\.)\s*(\d+)$"

    def _view(self, user, word, rest, options, text):
        """Views, cameras, pictures of the screen, and cues in Preview."""
        screen = self.screens.get(int(options.get("screen", 0)))
        if word == "preview":
            m = re.fullmatch(r"(off )?sequence (\d+)(?: cue ([\d.]+))?", rest, re.I)
            seq = m and self.sequence(int(m[2]))
            if not seq or (not m[1] and not seq.cue(m[3] or "")):
                raise CommandError("Object not found")
            assert user.profile.in_preview, "the plugin only does this in Preview"
            self.previewed_cue = None if m[1] else (seq.no, seq.cue(m[3]).no)
            seq._props.pop("previewcopy", None)
            if not m[1]:
                seq._props["previewcopy"] = Handle(self, seq.no, seq.name)
            return
        if word == "view":
            h = self._find("view " + rest)
            if not h or not screen:
                raise CommandError("Object not found")
            screen.view = dict(h.view)
            return
        self._asks(text, options)
        m = re.match(self.POOLED, rest, re.I)
        pool = self._pooled(user, m[1])
        h = next((q for q in pool._kids if q.no == int(m[2])), None)
        if word == "delete":
            if h:
                pool._kids.remove(h)
                h._valid = False
            return
        if not h:
            h = PoolObject(self, int(m[2]), "", pool, pool.name[:-1])
            pool._kids.append(h)
        if pool is user.profile.Views and screen:
            h.view = dict(screen.view)
        elif pool is self.images:
            # The trap: MA3 also answers OK when that screen is not open, and the picture is empty.
            h._props["filecontent"] = b""
            if screen and screen.view["3d"]:
                camera = screen.camera
                self.shots.append(Shot(self.now, self.previewed_cue, camera.name, dict(camera._props), int(options["xresolution"]), self.flash._props["rgba"]))
                color = (200, 0, 0) if not self.previewed_cue else (0, 0, self.previewed_cue[1] // 100)
                h._props["filecontent"] = png(color)

    def _pooled(self, user, kind):
        return {"view": user.profile.Views, "camera": user.profile.Cameras}.get(kind.lower(), self.images)

    def _preview(self, user: User, on: bool):
        if self.quirks.preview_stuck == ("on" if on else "off"):
            return
        assert on or not self.previewed_cue, "the cue would still be there when somebody goes to Preview again"
        entering = on and not user.profile.in_preview
        user.profile.in_preview = on
        if entering and self.quirks.transfer_programmer:
            for ui, v in user.profile.normal.programmer.items():
                self._put(user.env, ui, replace(v, active=True))

    def _oops(self, user: User, text, options):
        """Takes back the last command of this command line. Nothing happens while an undo group is open."""
        self._asks(text, options)
        if user is self.station and self.open_undo:
            return
        last = user.undo.pop() if user.undo else None
        assert last, "what this Oops does is not modeled"
        env, (env.programmer, env.times, env.selection) = last

    # -- selection and values --

    def _resolve_selection(self, text) -> list[int]:
        """Patch indices for 'Fixture 1 Thru 5 + 7', 'Fixture 201.1 Thru 3' or 'Group 3 + Group "All"'."""
        lists: list[tuple[str, list]] = []  # what one keyword is for: (fixture or group, [(+ or -, text), ...])
        for op, piece in re.findall(r'([+-])\s+((?:"[^"]*"|[^"+\s]|\s(?![+-]\s))+)', "+ " + text):
            m = re.fullmatch(r"(?:(fixture|group)\s+)?(.+)", piece.strip(), re.I)
            if m[1] or not lists:
                lists.append(((m[1] or "fixture").lower(), []))
            lists[-1][1].append((op, m[2]))
        out: list[int] = []
        for kind, items in lists:
            # The trap: within one list the dots of a cell are for all of its numbers.
            assert len(items) == 1 or not any("." in item for _, item in items), f"nobody knows what the console makes of {text}"
            for op, item in items:
                found = self._groups(item) if kind == "group" else self._fixtures(item)
                if not found:
                    raise CommandError("Object not found")
                out = [i for i in out if i not in found] if op == "-" else out + [i for i in found if i not in out]
        return out

    RANGE = re.compile(r'(?:"([^"]+)"|(\d[\d.]*)(?:\s+(thru)(?:\s+(\d[\d.]*))?)?)', re.I)

    def _groups(self, item) -> list[int]:
        m = self.RANGE.fullmatch(item)
        if not m:
            raise CommandError("Syntax Error")
        name, first, last = m[1], m[2], m[4] if m[3] else m[2]
        found = [g for g in self.pool.Groups._kids
                 if (name and g.name.lower() == name.lower()) or (first and int(first) <= g.no <= int(last or 9999))]
        return [self.fixture(fid).index for g in found for fid in g.fids]

    def _fixtures(self, item) -> list[int]:
        m = self.RANGE.fullmatch(item)
        if not m:
            raise CommandError("Syntax Error")
        name, first, last = m[1], m[2], m[4] if m[3] else m[2]
        if name:
            return [f.index for f in self.fixtures if f.name.lower() == name.lower()]
        if first.endswith("."):  # the fixture and everything in it
            return [f.index for f in self.fixtures if first[:-1] in (str(g.ref) for g in [f, *f.above])]
        inside, dot, cell = first.rpartition(".")
        if dot:
            if last is not None and "." in last and last != first:
                raise CommandError("Object not found")  # 201.1 Thru 201.3
            high = int((last or "1000000000").rpartition(".")[2])
            return [f.index for f in self.fixtures if f.is_cell and str(f._parent.ref) == inside and int(cell) <= f.no <= high]
        low, (high, dot, cell) = int(first), (last or "1000000000").partition(".")
        found = [f for f in self.fixtures if not f.is_cell and low <= f.fid <= int(high)]
        return [f.index for f in (filter(None, (self.fixture(f"{f.fid}.{cell}") for f in found)) if dot else found)]

    def _select_and_set(self, env, body, add=False):
        m = re.fullmatch(r"(.+?)\s+at\s+(.+)", body, re.I)
        found = self._resolve_selection(m[1] if m else body)
        # The trap: with active values in the programmer, a selection replaces the one before.
        if not add and any(v.active for v in env.programmer.values()):
            env.selection = []
        env.selection = env.selection + [i for i in found if i not in env.selection]
        if m:
            self._at(env, m[2], ["Dimmer"])

    def _attributes(self, text) -> list[str]:
        """The attributes in '"Pan" + "Tilt"'."""
        names = {a.lower(): a for a in ATTRIBUTES}
        found = [names.get(name.lower()) for name in re.findall(r'"([^"]+)"', text)]
        if None in found:
            raise CommandError("Object not found")
        return found

    def _channels(self, env, attributes) -> list[int]:
        """The channels that a command for these attributes is about, for the fixtures that are selected."""
        found = [ui for i in env.selection for a in attributes for ui in self.fixtures[i].reached(a)]
        return list(dict.fromkeys(found))

    def _with_cells(self, selection):
        """The selected fixtures and everything in them. Only the fixture itself is listed as selected."""
        chosen = [self.fixtures[i] for i in selection]
        return [*selection, *(f.index for f in self.fixtures if f not in chosen and any(a in chosen for a in f.above))]

    def _take(self, env, ui):
        """The trap: for each channel there is only one value among all users. Whoever sets one takes it away from
        the others for good. The half of it that is not set, absolute or relative, comes along."""
        for other in self.environments(env.name):
            if other is not env:
                for place in (ui, ui + RELATIVE):
                    v = other.programmer.pop(place, None)
                    if v and place not in env.programmer:
                        env.programmer[place] = v

    def _put(self, env, place, value: Value):
        self._take(env, int(place))
        env.programmer[place] = value

    def _displace(self, env, places):
        """Setting pan or tilt takes the XYZ of the same fixture out of the programmer, and the other way round."""
        for place in self.displaced(env.programmer, places):
            del env.programmer[place]

    def displaced(self, rows, places) -> set[float]:
        """Which of these rows go because the fixture uses another group of the same kind now."""
        now = {}
        for place in places:
            f, a = self.channels[int(place)]
            if group := ACTIVATION.get(a):
                now[f.index, DEACTIVATION.get(group)] = group
        out = set()
        for place in rows:
            f, a = self.channels[int(place)]
            group = ACTIVATION.get(a)
            if group and now.get((f.index, DEACTIVATION.get(group)), group) != group:
                out.add(place)
        return out

    AT = re.compile(r"(?:(absolute|relative) )?(percent )?(full|zero|-?\d+(?:\.\d+)?|release|remove)", re.I)

    def _at(self, env, target, attributes, named=False):
        target = target.strip()
        if m := re.fullmatch(r"preset (\d+)\.(\d+)", target, re.I):
            # OK even when the preset does not exist or nothing is selected.
            preset = self._find(target)
            return preset and self._apply_preset(env, preset, attributes if named else None)
        channels = self._channels(env, attributes)
        if m := re.fullmatch(r"(fade|delay) (\d+(?:\.\d+)?)", target, re.I):
            for ui in channels:
                self._take(env, ui)
                env.times[ui] = m[1].lower(), float(m[2])
            return
        m = self.AT.fullmatch(target)
        if not m:
            raise CommandError("Syntax Error")
        offset, word = RELATIVE if (m[1] or "").lower() == "relative" else 0, m[3].lower()
        for ui in channels:
            f, a = self.channels[ui]
            if word in ("release", "remove"):
                self._put(env, ui + offset, Value(0.0, release=word == "release", remove=word == "remove"))
                continue
            level = {"full": 100.0, "zero": 0.0}.get(word)
            if level is None:
                level = float(word)
                if a in ("Pan", "Tilt") and not m[2]:
                    level = level / DEGREES * 100 + (0 if offset else 50)
            self._by_hand(env, ui + offset, level)
        # The trap: the others of the same activation group come along.
        groups = {ACTIVATION[a] for a in attributes if a in ACTIVATION}
        for ui in self._channels(env, [a for a, group in ACTIVATION.items() if group in groups and a not in attributes]):
            place, a = ui + offset, self.channels[ui][1]
            if place not in env.programmer:
                self._take(env, ui)
            old = env.programmer.get(place)
            level = 0.0 if offset else self.stage().get(ui, DEFAULTS[a]) if env.name == "Normal" else DEFAULTS[a]
            env.programmer[place] = replace(old, active=True, by_hand=True) if old else Value(level, by_hand=True)
            channels.append(ui)
        self._displace(env, channels)

    def _by_hand(self, env, place, level):
        """Traps: the preset stays visible on the value, and of a phaser only the first step changes."""
        self._take(env, int(place))
        old = env.programmer.get(place) or Value(level)
        env.programmer[place] = Value(level, old.preset, True, (level, *old.steps[1:]) if old.steps else (), by_hand=True)

    def _apply_preset(self, env, preset: Preset, attributes=None):
        done = []
        for i in self._with_cells(env.selection):
            f = self.fixtures[i]
            if preset.fixtures is not None and f.owner.fid not in preset.fixtures:
                continue
            for name, v in preset.values.items():
                a = name.partition(" ")[0]
                if a in f.attributes and (attributes is None or a in attributes):
                    steps = tuple(map(float, v)) if isinstance(v, tuple) else ()
                    place = self.ui(f.ref, name)
                    self._put(env, place, Value(steps[0] if steps else float(v), preset, steps=steps))
                    done.append(place)
        self._displace(env, done)

    # -- cues --

    CUE = r"sequence (\d+) cue (\d+(?:\.\d{1,3})?)(?: part (\d+))?"

    def _cue_address(self, text):
        m = re.fullmatch(self.CUE, text, re.I)
        if not m:
            raise CommandError("Syntax Error")
        return int(m[1]), round(float(m[2]) * 1000), int(m[3]) if m[3] else None

    @contextmanager
    def _editing(self, seq: Sequence, k: int):
        """
        Around everything that changes the values of cue k. Afterwards the console writes values into cues
        behind it, so that they go on looking as they did: with Cue Only into the next cue, and always into
        those with a tracking break. That was measured with both halves of a channel in all combinations:
          - It thinks of the channels whose own value in the edited part is another one now, of both halves.
            The same number with another preset is another value. But not of what a store takes out without
            a word, see Edit.taken.
          - When the same tracks in as before, it writes nothing. For a tracking break that means in cue k,
            whatever the tracking distances are.
          - When neither half is there, in that cue or in one in between, it writes both of them: what
            tracked in before, or a release for something new.
          - When one half is there, it writes the other one if the part has or had it. But nothing at all
            when nothing tracked in before.
          - It always writes into the first part.
        The trap: a tracking break that does not cover a channel does something too. When there is only one
        half of it on the way there, the console writes the other one next to that, in any cue, if the part
        has it now. On the way means up to the last cue with a break, or up to a Release cue in front of that.
        The second trap: when the halves come from different parts, it does not see one of them, see seen().
        The third trap: after copying a part it writes nothing at all.
        """
        def own():
            cue = seq.cue(k / 1000)
            return {ui: v for p in (cue._kids if cue else ()) if edit.part in (None, p.no) for ui, v in p.values.items()}

        def seen(look):
            """What the console takes for the look of a channel: {channel: (for a part that has nothing of it, for one
            that has the other half)}. For halves from different parts that is only one row, or one value."""
            out = {}
            for ui in {int(ui) for ui in look}:
                both = {h: look[h][0] for h in (ui, ui + RELATIVE) if h in look}
                if len({look[h][1].no for h in both}) == 2:
                    row = look[ui][1].values
                    out[ui] = {h: row[h] for h in both if h in row}, {ui + RELATIVE: both[ui + RELATIVE]}
                else:
                    out[ui] = both, both
            return out

        follower = next((c for c in seq.cues if c.no > k), None)
        rows = {p.no: dict(p.values) for cue in [seq.cue(k / 1000)] if cue for p in cue._kids}
        old, old_behind, tracked_in = seen(seq.look(k, plain=True, releases=True)), {}, {}
        if follower:
            old_behind, tracked_in = (seen(seq.look(follower.no, releases=True, own=own)) for own in (True, False))
        edit = Edit()
        yield edit
        if edit.silent:
            return
        was = {ui: v for no, values in rows.items() if edit.part in (None, no) for ui, v in values.items()}
        now, new = own(), seq.look(k, plain=True, releases=True, part=edit.part)
        changed = {int(ui) for ui in {**was, **now} if not same_value(was.get(ui), now.get(ui))}
        thinks_of = {ui for ui in {**was, **now} if int(ui) in changed and (ui in now or ui not in edit.taken)}

        def differ(old, new):
            """The channels that look different now, as far as the console sees it."""
            return {ui for ui in {int(h) for h in thinks_of} if not all(
                same_value(old[ui][0].get(h) if ui in old else None, new[h][0] if h in new else None) for h in (ui, ui + RELATIVE))}

        def keep(ui, cue, old, there, tracked_in, only=None):
            halves, part = (ui, ui + RELATIVE), cue._kids[0]
            old = old.get(ui, ({}, {}))[any(h in part.values for h in halves)]
            empty = not any(h in there for h in halves)
            for h in halves:
                if h not in there and ((empty and h in old) or (h in (only or thinks_of) and (empty or tracked_in))):
                    part.values[h] = replace(old.get(h) or Value(0.0, release=True), active=False, cooked=False)

        if edit.cue_only and follower and not seq.releases(follower):
            there = set(follower.own)
            for ui in differ(tracked_in, seq.look(follower.no, releases=True, own=False, part=edit.part)):
                keep(ui, follower, old_behind, there, ui in tracked_in)
        behind = [cue for cue in seq.cues if cue.no > k and seq.tracking == "Yes"]
        while behind and not behind[-1].breaks:
            behind.pop()
        end = next((i + 1 for i, cue in enumerate(behind) if cue.release), len(behind))
        for ui in differ(old, new):
            there, having = set(), []
            for cue in behind[:end]:
                there |= set(cue.own) & {ui, ui + RELATIVE}
                having += [cue] if set(cue.own) & {ui, ui + RELATIVE} else []
                if cue.breaks and not cue.release and cue.breaks.covers(ui):
                    keep(ui, cue, old, there, ui in old)
                    there |= set(cue.own) & {ui, ui + RELATIVE}
                elif cue is behind[end - 1] and having and now:
                    keep(ui, having[0], old, there, ui in old, now)

    def _store(self, user, rest, options, text):
        self._asks(text, options)
        if m := re.fullmatch(r"macro (\d+)(?:\.(\d+))?", rest, re.I):
            macro = next((q for q in self.pool.Macros._kids if q.no == int(m[1])), None)
            if not macro:
                macro = Handle(self, int(m[1]), "", self.pool.Macros, "Macro")
                self.pool.Macros._kids.append(macro)
            if m[2]:
                line = Handle(self, int(m[2]), "", macro, "MacroLine")
                line._props = {"command": ""}
                macro._kids.append(line)
            return
        if re.fullmatch(r"preset \d+\.\d+", rest, re.I):
            return self._store_preset(user, rest, options)
        no, k, part_no = self._cue_address(rest)
        if len({"merge", "overwrite", "remove"} & set(options)) > 1:
            raise CommandError("Syntax Error")
        env, rows = user.env, self._to_store(user, options)
        taken = set(rows)
        cue_only = options.get("cueonly", self._preference(user, "cueonly"))
        if cue_only not in ("Off", "On"):
            raise CommandError("Syntax Error")

        seq = self.sequence(no) or self.add_sequence(no)
        if seq._locked:
            raise CommandError("Cannot Create Object")
        with self._editing(seq, k) as edit:
            edit.part, edit.cue_only = part_no or 0, cue_only == "On"
            cue = seq.cue(k / 1000) or seq.add_cue(k / 1000)
            part = cue.part(part_no or 0)
            if part and cue.own and not {"merge", "overwrite", "remove"} & set(options):
                self.popups.append("store mode not given: " + text)
            part = part or cue.add_part(part_no or 0)
            if "remove" in options:
                gone, rows = {place for ui in rows for place in (ui, ui if ui % 1 else other_half(ui))}, {}
            else:
                gone = edit.taken = set(part.values) if "overwrite" in options else self.displaced(part.values, rows)
                gone = gone | {ui for ui, v in rows.items() if v.remove}  # At Remove
                if self.quirks.remove_damages and any(v.remove for v in rows.values()):
                    next(p for p in cue._kids if p is not part and p.values).values.popitem()
                rows = {ui: v for ui, v in rows.items() if not v.remove}
            part.values = {ui: v for ui, v in part.values.items() if ui not in gone} | rows
            if not cue.allow_duplicates:
                self._clean_up(cue, part)
        # The trap: from now on these values are in the programmer, but not active.
        for ui in taken:
            if ui in env.programmer:
                env.programmer[ui].active = False

    def _clean_up(self, cue, part):
        """
        What a store takes out of the other parts, unless the cue allows duplicates: what the part has too,
        stored now or before. The other half of a channel goes along with one that follows a preset. The trap:
        when there are channels that leave a part completely, the single halves of others stay in it this time.
        """
        for other in cue._kids:
            theirs, gone = other.values, {}
            for ui in {int(h) for h in theirs} if other is not part else ():
                halves = {h for h in (ui, ui + RELATIVE) if h in theirs}
                both = {h for h in halves if h in part.values}
                gone[ui] = halves if any(theirs[h].preset for h in both) else both
            complete = {ui for ui, halves in gone.items() if halves and len(halves) == sum(h in theirs for h in (ui, ui + RELATIVE))}
            out = {h for ui, halves in gone.items() if not complete or ui in complete for h in halves}
            other.values = {h: v for h, v in theirs.items() if h not in out}
            if self.quirks.leaves_zero and other.no > part.no:
                other.values |= {h: Value(0.0, active=False) for h in out if not h % 1}

    def _store_preset(self, user, ref, options):
        rows = self._to_store(user, options)
        values = {self.attribute(ui): v.level for ui, v in rows.items()}
        if not self._find(ref):
            self.add_preset(ref.split(" ")[1], "", values, [self.channels[int(ui)][0].owner.fid for ui in rows])
        elif "merge" in options:
            self.update_preset(ref.split(" ")[1], values)
        else:
            raise CommandError("Canceled")

    def _preference(self, user, name):
        return user.profile.StorePreferences._props[name]

    def _to_store(self, user, options) -> dict[float, Value]:
        """What a Store takes. The traps: the settings of the user count unless an option says otherwise."""
        env = user.env
        if self.quirks.store_nothing:
            return {}
        if "programmer" not in options and self._preference(user, "storesource") == "Output":
            return {ui: Value(level, None, False) for ui, (_, level) in self.output().items()}
        take = "Active" if "active" in options else self._preference(user, "channelfilter")
        chosen = {ui for i in self._with_cells(env.selection) for ui in self.fixtures[i].channels}
        return {ui: v.stored() for ui, v in env.programmer.items()
                if (v.active or take.startswith("All")) and (int(ui) in chosen or "Selected" not in take)}

    def _delete(self, rest, options, text):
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
        with self._editing(seq, k) as edit:
            edit.part = part_no
            if part_no is not None:
                part = cue.part(part_no)
                if not part:
                    raise CommandError("Object not found")
                cue._kids.remove(part)
                part._valid = False
            else:
                seq._kids.remove(cue)
                cue._valid = False
                for s in self.pool.Sequences._kids:
                    if s.current is cue:
                        s.start(None)

    def _copy(self, user, rest, options, text):
        """
        Of a cue, or of one part of it. The traps: with a part the properties of the cue itself do not come along,
        "Cue Only" does nothing, and a new cue also gets an empty part 0. And copying a cue as a whole can break
        the console when one part has the absolute and another one the relative value of a channel.
        """
        self._asks(text, options)
        source, _, target = rest.partition(" At ")
        no, k, part_no = self._cue_address(source)
        to_no, to_k, to_part = self._cue_address(target)
        from_cue = self.sequence(no) and self.sequence(no).cue(k / 1000)
        to_seq = self.sequence(to_no)
        if not from_cue or not to_seq or options.get("copycuesource") != "Content" or part_no != to_part:
            raise CommandError("Object not found")
        parts = from_cue._kids if part_no is None else [p for p in from_cue._kids if p.no == part_no]
        if not parts:
            raise CommandError("Object not found")
        existing = to_seq.cue(to_k / 1000)
        if existing and options.get("copycuedestination") != "Overwrite":
            self.popups.append("copy over an existing cue: " + text)
            raise CommandError("Canceled")
        self.dead = self.dead or (part_no is None and from_cue.is_split)
        with self._editing(to_seq, to_k) as edit:
            edit.silent = part_no is not None
            edit.cue_only = options.get("cueonly", self._preference(user, "copycueonly")) == "On"
            cue = existing or to_seq.add_cue(to_k / 1000)
            if part_no is None:
                cue._kids = []
                for name in ("trigger", "trigger_time", "release", "breaks", "asserts", "allow_duplicates", "note"):
                    setattr(cue, name, getattr(from_cue, name))
            for p in parts:
                q = cue.part(p.no) or cue.add_part(p.no)
                q.own_name, q.times, q.command, q.tracking_distance = p.own_name, dict(p.times), p.command, p.tracking_distance
                q.values = {ui: replace(v, cooked=v.cooked and not self.quirks.copy_bakes) for ui, v in p.values.items()}
                if self.quirks.copy_drops and q.values:
                    q.values.pop(next(iter(q.values)))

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
        if not h.is_locked and not self.quirks.ignore_set:  # otherwise it is silently ignored
            h.write(m[2].lower(), m[3])

    # -- labels, executors, playback --

    def _find(self, text):
        """Handle for an address like 'Sequence 5', 'Page 1.201' or 'Macro 3.1'."""
        return self._known(text) or next(filter(None, (area.find(self, text) for area in AREAS)), None)

    def _known(self, text):
        if m := re.match(self.POOLED, text, re.I):
            return next((q for q in self._pooled(self.station, m[1])._kids if q.no == int(m[2])), None)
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
        m = re.fullmatch(r"(sequence|macro|page|filter|world) (\d+)(?:\.(\d+))?", text, re.I)
        if not m:
            return None
        h = next((q for q in getattr(self.pool, m[1].capitalize() + "s")._kids if q.no == int(m[2])), None)
        return next((q for q in h._kids if q.no == int(m[3])), None) if h and m[3] else h

    def _label(self, rest):
        m = re.fullmatch(r'(.+?) "([^"]*)"', rest)
        h = m and self._find(m[1])
        if not h:
            raise CommandError("Object not found")
        if self.quirks.ignore_set:
            return
        # The trap: labeling an executor renames the sequence that is on it.
        h = h.target if isinstance(h, Executor) else h
        if isinstance(h, Cue):
            h = h._kids[0]
        h.rename(m[2]) if isinstance(h, Part) else setattr(h, "name", m[2])

    def _assign(self, rest, options, text):
        source, _, target = rest.partition(" At ")
        m = re.fullmatch(r"page (\d+)\.(\d+)", target, re.I)
        h = self._find(source)
        cue = self._find(target)
        if isinstance(h, Mask) and isinstance(cue, Cue):
            cue.breaks = h
            return
        if not m or not h:
            raise CommandError("Object not found")
        page = next((p for p in self.pool.Pages._kids if p.no == int(m[1])), None)
        if not page:
            page = Handle(self, int(m[1]), f"Page {m[1]}", self.pool.Pages, "Page")
            self.pool.Pages._kids.append(page)
        e = next((q for q in page._kids if q.no == int(m[2])), None)
        if not e:
            e = Executor(self, int(m[2]), "", page)
            page._kids.append(e)
        elif e.target:
            self._asks(text, options)
        e.target = h

    def _play(self, word, rest, why):
        """The trap: all of this shows up a frame later, the position and the output together."""
        if word == "goto":
            no, k, _ = self._cue_address(rest)
            self.sequence(no).waiting = self.sequence(no).cue(k / 1000), False, why
            return
        h = self._find(rest)
        seq = h.target if isinstance(h, Executor) else h
        if not isinstance(seq, Sequence):
            raise CommandError("Object not found")
        numbers = [c.no for c in seq.cues]
        at = numbers.index(seq.current.no) if seq.running else -1
        if word == "off":
            seq.waiting = None, False, why
        elif word in ("go+", "on", "toggle", "flash"):
            if not seq.running or not seq.ends(seq.current):
                seq.waiting = seq.cues[(at + 1) % len(numbers)], at + 1 == len(numbers), why
            elif seq.switches_off:
                seq.waiting = None, False, why
        elif word == "go-":
            seq.waiting = seq.cues[max(at - 1, 0)], False, why
        elif word == "top":
            seq.waiting = seq.cues[0], False, why


# ---- the Lua side ------------------------------------------------------------


class Console(Show):
    """A show plus the Lua functions of MA3, with the plugin loaded."""

    FIRST_RT = 1000  # the numbers of the outputs are not those of the channels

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
        for area in AREAS:
            area.install(self)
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

    def _row(self, absolute: Value | None, relative: Value | None, output: float | None = None, times=None, cue=False):
        """What the console says about a channel.   output: its level on stage, for a programmer"""
        both = [(absolute, "absolute", "abs", 2), (relative, "relative", "rel", 4)]
        t: dict = {i: {} for i in range(1, max(len(v.steps) if v else 1 for v, *_ in both) + 1 or 2)}
        t = t or {1: {}}
        for v, level, short, bit in both:
            if not v:
                continue
            t |= {key: x for key, x in v.more.items() if key != "steps"}
            for i, shape in enumerate(v.more.get("steps", ()), 1):
                t.setdefault(i, {}).update(shape)
            for i, x in enumerate(v.steps or (v.level,), 1):
                step = t.setdefault(i, {})
                step[level] = 6600.0 if v.release else float(x)
                if v.release or v.remove:
                    step[f"{short}_{'release' if v.release else 'remove'}"] = True
                # The trap: the preset stays on a value that was changed by hand. Only this mask tells.
                if v.by_hand or not (v.preset or v.step_presets):
                    step["mask_individual"] = step.get("mask_individual", 0) | bit
                if i <= len(v.step_presets):
                    step["integrated"] = v.step_presets[i - 1]
                    step["mask_integrated"] = step.get("mask_integrated", 0) | bit
            if v.preset:
                t[f"{short}_preset"] = v.preset
        if absolute:
            for i in t:
                if isinstance(i, int) and "absolute" in t[i]:
                    t[i]["absolute_value"] = int(t[i]["absolute"] * 167772.16)
        elif output is not None:
            # The trap: next to a relative value, and when only a fade was set, the absolute one is the output.
            for i in t:
                if isinstance(i, int):
                    t[i]["absolute"] = output
        t["mask_active_value"] = sum(bit for v, _, _, bit in both if v and v.active)
        t["mask_active_phaser"] = {None: 64, "fade": 68, "delay": 72}[times and times[0]]
        t["mask_cooked"] = 511 if any(v and v.cooked for v, *_ in both) else 0
        if times:
            t[times[0]] = times[1]
        if cue:
            # The trap: a value that was stored to another part later on is still listed here.
            for i in t:
                if isinstance(i, int) and not absolute:
                    t[i]["absolute"] = 0.0
            t["mask_active_value"] = t["mask_active_phaser"] = 0
            t["dict_flags"] = {"has_absolute": int(absolute is not None), "has_relative": int(relative is not None)}
        return t

    def _prog_phaser(self, ui, phaser_only):
        """The trap: it shows the value of whichever user has the channel."""
        self.now += self.seconds_per_read
        self.reads += 1
        env = self.station.env
        for e in [env, *self.environments(env.name)]:
            absolute, relative, times = e.programmer.get(ui), e.programmer.get(ui + RELATIVE), e.times.get(ui)
            if absolute or relative or times:
                output = self.stage().get(ui, DEFAULTS[self.channels[ui][1]]) if env.name == "Normal" else None
                return self.table(self._row(absolute, relative, output, times))
        return None

    def _preset_data(self, handle, phasers_only, by_fixtures):
        """The trap: only the values of a cue can be read like this, not those of a programmer."""
        if self.quirks.values_unreadable or not handle._valid or not isinstance(handle, Part):
            return None
        channels = {int(ui) for ui in handle.values}
        rows = {ui: self._row(handle.values.get(ui), handle.values.get(ui + RELATIVE), cue=True) | {"ui_channel_index": ui} for ui in channels}
        return self.table({**rows, "count": len(rows)})

    def _object(self, address):
        if self._freezes(address.lower()):
            self.frozen.append(address)
            raise SystemExit("this freezes onPC 2.5.1 for good")
        return self._find(address)

    def _freezes(self, address) -> bool:
        """Questions that never return. The console also knows T, Th and Thr."""
        if re.search(r"\b(page|exec\w*)\b.*\d\s*(t|th|thr|thru|-)\s*(\d|$)", address) or re.match(r"exec\w*\s+\d+\.\d", address):
            return True
        m = re.match(r'(?:fixture|channel|houselights|multipatch|marker|media)\s+("[^"]*"|\d+)((?:\.\d+)+)', address)
        return bool(m) and self.fixture((m[1] + m[2]).rpartition(".")[0]) is None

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
            return self.command(self.station, text), self.table({})

        def create_undo(label):
            self.open_undo.append(Handle(self, name=label))
            return self.open_undo[-1]

        def close_undo(undo):
            self.open_undo.remove(undo)
            self.station.undo.append(None)

        def set_var(variables, name, value):
            variables.data[name] = value
            return True

        def set_prog_phaser(ui, data):
            """Unlike a command it leaves the other channels alone."""
            f, a = self.channels[ui]
            self._put(self.station.env, ui, Value(float(data[1]["absolute"]), by_hand=True))
            self.note_stage(f"SetProgPhaser {f.name} {a}")

        def attribute_index(name):
            names = [a.lower() for a in ATTRIBUTES]
            return names.index(name.lower()) if name.lower() in names else ()

        def ui_channel_index(sf, attribute):
            f = self.fixtures[sf]
            name = ATTRIBUTES[attribute]
            return f.channels[f.attributes.index(name)] if name in f.attributes else ()

        def ui_channel(ui):
            f, a = self.channels[ui]
            return self.table({"sf_index": f.index, "rt_index": self.FIRST_RT + ui, "attr_index": ATTRIBUTES.index(a)})

        def rt_channel(rt):
            ui, sources = rt - self.FIRST_RT, self.output()
            info = {name: sources[place][0] for name, place in (("cue_part", ui), ("effect", ui + RELATIVE)) if place in sources}
            return self.table({"ui_index_first": ui, "rt_index": rt, "info": {} if self.quirks.no_sources else info})

        def rt_channels(sf, handles):
            out = []
            for ui in self.fixtures[sf].channels:
                h = Handle(self, ui)
                h._props = {"coarse": f"1.{ui + 1}"}
                out.append(h if handles else self.FIRST_RT + ui)
            return self.table(out)

        kinds = {name: Handle(self, i, name) for i, name in enumerate(dict.fromkeys(DEACTIVATION.values()), 1)}
        groups = {name: Handle(self, i, name) for i, name in enumerate(dict.fromkeys(ACTIVATION.values()), 1)}
        for name, h in groups.items():
            h._props["deactivationgroup"] = kinds[DEACTIVATION[name]]
        attributes = [Handle(self, i, a) for i, a in enumerate(ATTRIBUTES)]
        for h in attributes:
            if h.name in ACTIVATION:
                h._props["activationgroup"] = groups[ACTIVATION[h.name]]
        root = Handle(self, name="Root")
        root.MANetSocket = self.socket
        colors = Handle(self, name="Display")
        colors._kids = [self.flash]
        root.ColorTheme = Handle(self, name="ColorTheme")
        root.ColorTheme.ColorGroups = Handle(self, name="ColorGroups")
        root.ColorTheme.ColorGroups._kids = [colors]
        show_data = Handle(self, name="ShowData")
        show_data.Users = Handle(self, name="Users")
        show_data.Users._kids = self.users

        functions = {
            "fake_command": command, "CreateUndo": create_undo, "CloseUndo": close_undo,
            "CurrentUser": station, "CurrentProfile": lambda: self.station.profile,
            "CurrentEnvironment": lambda: self.station.env,
            "DataPool": lambda: self.preview_pool if self.station.profile.in_preview else self.pool,
            "Root": lambda: root, "ShowData": lambda: show_data,
            "SelectedSequence": lambda: self.station.profile.selected_sequence,
            "GlobalVars": lambda: self.global_vars, "UserVars": lambda: self.station.profile.vars,
            "GetVar": lambda variables, name: variables.data.get(name), "SetVar": set_var,
            "GetSubfixtureCount": lambda: len(self.fixtures),
            "GetSubfixture": lambda i: self.fixtures[i] if 0 <= i < len(self.fixtures) else None,
            "GetUIChannelCount": lambda: len(self.channels), "GetUIChannel": ui_channel,
            "GetUIChannels": lambda sf, handles: self.table(self.fixtures[sf].channels),
            "GetUIChannelIndex": ui_channel_index, "GetAttributeIndex": attribute_index,
            "GetAttributeByUIChannel": lambda ui: attributes[ATTRIBUTES.index(self.channels[ui][1])],
            "GetProgPhaser": self._prog_phaser, "SetProgPhaser": set_prog_phaser, "GetPresetData": self._preset_data,
            "GetRTChannels": rt_channels, "GetRTChannel": rt_channel,
            "GetDMXValue": lambda address, universe, percent: self.stage().get(address - 1, 0) if universe == 1 else None,
            "GetDMXUniverse": lambda universe, percent: self.table({ui + 1: v for ui, v in self.stage().items()}) if universe == 1 else None,
            "ObjectList": self._object_list, "GetObject": self._object,
            "SelectionFirst": lambda: next(iter(self.station.env.selection), None), "SelectionNext": self._selection_next,
            "IsObjectValid": lambda h: h._valid, "NeedShowSave": lambda: True, "Time": self._clock,
            "GetDisplayByIndex": lambda i: self.screens.get(i),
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
