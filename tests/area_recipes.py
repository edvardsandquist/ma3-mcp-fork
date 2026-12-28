"""What the simulated console and the general tests need to know about recipes, phasers and MAtricks. As measured on onPC 2.5.1."""

import json
import re

from ma3_mcp import server

LINE = r"sequence (\d+) cue (\d+(?:\.\d{1,3})?) part (\d+)\.(\d+)"
PART = r"sequence (\d+) cue (\d+(?:\.\d{1,3})?)(?: part (\d+))?"
AXES = ("X", "Y", "Z")
WHOLE = {a + n for a in AXES for n in ("", "Wings", "Group", "Block", "Width", "Shift", "Shuffle")}
NUMBER = {f"{n}{side}{a}" for n in ("Phase", "Speed", "Fade", "Delay") for side in ("From", "To") for a in AXES}
FLAGS = {a + n for a in AXES for n in ("Inv", "InvB", "InvG", "InvW")} | {f"Invert{a}" for a in AXES}
WORDS = {"PhaserTransform", "SpeedMasterOverride"}
FIELDS = {name.lower(): name for name in WHOLE | NUMBER | FLAGS | WORDS}


def call(tool, *args, **options):
    return json.loads(tool(*args, **options))


def handles():
    import fake_ma3  # it imports this module

    return fake_ma3


def shown(name, v):
    """A field as (raw value, text to edit)."""
    if name in FLAGS:
        return (True, "Yes") if v else (False, "No")
    if v is None:
        return None, "" if name in WORDS else "None"
    if name in WHOLE:
        return (v if v >= 0 else 2**32 + v), str(int(v))  # the trap: a negative one is a huge number
    if name.startswith("Speed") and name in NUMBER:
        return v, f"{v / 60:.2f}"  # the trap: the text is in Hz, but it is set in BPM
    return v, str(v)


def make_classes():
    fake = handles()

    class Matricks(fake.Handle):
        kind = "MAtricks"

        def __init__(self, show, no, name, parent, **fields):
            super().__init__(show, no, name, parent)
            self.fields = {FIELDS[k.lower()]: v for k, v in fields.items()}

        def _property(self, key):
            if key in FIELDS:
                raw, text = shown(FIELDS[key], self.fields.get(FIELDS[key]))
                return raw, text, text
            return super()._property(key)

    class Line(fake.Handle):
        """A recipe line. It has no number of its own."""

        kind = "StandardRecipe"

        def __init__(self, show, parent):
            super().__init__(show, None, "", parent)
            self.selection = self.values = self.matricks = self.filter = None
            self.enabled, self.fields, self.empty = True, {}, False
            self.internal = False  # it took what was in the programmer instead of a preset

        @property
        def name(self):
            what = "Int. Preset 1" if self.internal else self.values and self.values.name
            return f"[{f'{self.selection.no} ' + repr(self.selection.name) if self.selection else ''}/{what or ''}]"

        @name.setter
        def name(self, value):
            pass

        def Addr(self):
            return f"{self._parent.Addr()}.{self._parent._kids.index(self) + 1}"

        def _property(self, key):
            if key in ("selection", "values", "preset", "matricks", "filter"):
                h = getattr(self, "values" if key == "preset" else key)
                return (h,) * 3
            if key == "no":
                return (None,) * 3
            if key == "enabled":
                return self.enabled, *("Yes" if self.enabled else "No",) * 2
            if key == "emptylastcooking":
                return self.empty, *("Yes" if self.empty else "No",) * 2
            if key == "failedcookedpart":
                return ("Matricks" if self.empty else "None",) * 3
            if key in FIELDS:
                name = FIELDS[key]
                raw, text = shown(name, self.fields.get(name))
                if self.fields.get(name) is None and self.matricks and self.matricks.fields.get(name) is not None:
                    raw, text = shown(name, self.matricks.fields[name])
                    return raw, text, f"<{text}>"
                return raw, text, text
            return super()._property(key)

        def setting(self, name):
            v = self.fields.get(name)
            return v if v is not None or not self.matricks else self.matricks.fields.get(name)

        def write(self, key, value):
            if key in ("selection", "values", "preset", "matricks", "filter"):
                # The trap: only Assign fills these. Set answers OK and empties them.
                setattr(self, "values" if key == "preset" else key, None)
            elif key == "enabled":
                self.enabled = value.lower() == "yes"
            elif key not in FIELDS:
                raise fake.CommandError("Illegal property")
            elif FIELDS[key] in FLAGS:
                self.fields[FIELDS[key]] = value.lower() == "yes" or None
            elif FIELDS[key] in WORDS:
                self.fields[FIELDS[key]] = value or None
            elif value == "None":
                self.fields[FIELDS[key]] = None
            elif not re.fullmatch(r"-?\d+(\.\d+)?", value):
                raise fake.CommandError("Illegal value")
            else:
                v = float(value)
                nothing = key[1:] in ("wings", "group", "block", "width") and v <= 0
                self.fields[FIELDS[key]] = None if nothing else int(v) if FIELDS[key] in WHOLE else v

        def copy(self, parent):
            new = Line(self._show, parent)
            for name in ("selection", "values", "matricks", "filter", "enabled", "internal", "empty"):
                setattr(new, name, getattr(self, name))
            new.fields = dict(self.fields)
            return new

    return Matricks, Line


def spread(line, name, i, n):
    """What the field gives to number i of n fixtures. With wings the second half mirrors the first."""
    first, last = line.setting(f"{name}FromX"), line.setting(f"{name}ToX")
    if first is None or last is None:
        return first if last is None else last
    wings = line.setting("XWings") or 1
    size = -(-n // wings)
    wing, place = divmod(i, size)
    return first + (last - first) * (place if wing % 2 == 0 else size - 1 - place) / size


def cook(console, part, command=False):
    """
    The console does this by itself after every change of a line. What a part cooks goes out of the other parts of the
    cue. The traps: it does not come back when the line goes away, only when the whole cue is cooked. And values that were
    stored by hand hide those of a line, until the command Cook replaces them all.
    """
    fake = handles()
    cooked = {}
    for line in part._kids:
        preset, found = line.values, {}
        chosen = [console.fixture(fid) for fid in line.selection.fids] if line.selection else []
        for i, f in enumerate(chosen):
            for name, level in (preset.values if preset else {}).items():
                attribute, _, relative = name.partition(" ")
                if preset.fixtures and f.fid not in preset.fixtures:
                    continue
                for ui in f.reached(attribute):
                    steps, more = level if isinstance(level, tuple) else (), dict(getattr(preset, "more", {}).get(name, {}))
                    phase, speed = spread(line, "Phase", i, len(chosen)), spread(line, "Speed", i, len(chosen))
                    if steps:
                        more["phase"] = ((phase or 0) + more.get("phase", 0)) % 360
                        more["speed"] = more.get("speed", 1.0) if speed is None else speed / 60
                    for key in ("Fade", "Delay"):
                        if (v := spread(line, key, i, len(chosen))) is not None:
                            more[key.lower()] = v
                    found[ui + (fake.RELATIVE if relative else 0)] = fake.Value(
                        float(steps[0] if steps else level), preset, False, steps, cooked=True, more=more)
        line.empty = not found
        if line.enabled:
            cooked |= found
    by_hand = {ui: v for ui, v in part.values.items() if not v.cooked and not (command and ui in cooked)}
    part.values = by_hand | {ui: v for ui, v in cooked.items() if ui not in by_hand}
    for other in part._parent._kids:
        if other is not part:
            other.values = {ui: v for ui, v in other.values.items() if ui not in cooked}


def cook_cue(console, cue):
    for part in cue._kids:
        cook(console, part, command=True)


# ---- for the general tests -----------------------------------------------------


def show(console):
    """A phaser preset, a MAtricks and a cue 5 with two recipe lines."""
    if console.sequence(1).cue(5):
        return
    Matricks, Line = make_classes()
    wave = console.add_preset("21.2", "Wave", {"Dimmer": (0.0, 100.0)})
    wave.more = {"Dimmer": {"speed": 0.5, "phase": 0.0, "measure": 100.0}}
    console.pool.MAtricks._kids.append(Matricks(console, 5, "Mirror", console.pool.MAtricks, XWings=2))
    part = console.sequence(1).add_cue(5, {}, "Effect").part(0)
    group, blue = console._find("Group 1"), console._find("Preset 4.2")
    for preset, fields in ((wave, {"PhaseFromX": 0.0, "PhaseToX": 360.0}), (blue, {})):
        line = Line(console, part)
        line.selection, line.values, line.fields = group, preset, dict(fields)
        part._kids.append(line)
    cook(console, part)


def with_recipes(console):
    with console.lock:
        show(console)


def changed(tool, *args, **options):
    def before(console):
        with_recipes(console)
        return call(tool, *args, **options)["change_id"]
    return before


def undo(change):
    return call(server.ma3_undo_change, change)


# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {
    "ma3_get_recipes": [1],
    "ma3_set_recipe": [20, "1", "4.1"],
    "ma3_delete_recipe": [1, 1],
    "ma3_store_phaser": ["21.40", {"Dimmer": [0, 100]}],
}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {
    "recipe into a new cue": (with_recipes, lambda _: call(server.ma3_set_recipe, 20, "Spots", "21.2", matricks="5", phase=[0, 360], speed=15)),
    "change a recipe": (with_recipes, lambda _: call(server.ma3_set_recipe, 5, line=1, wings=2, preset="4.1", enabled=True, override=True)),
    "delete a recipe": (with_recipes, lambda _: call(server.ma3_delete_recipe, 5, 1, override=True)),
    "undo of a recipe": (changed(server.ma3_set_recipe, 5, line=1, wings=2, override=True), undo),
    "phaser": (None, lambda _: call(server.ma3_store_phaser, "21.40", {"Pan": [-10, 10], "Tilt": [-10, 10]}, 15, "Circle", True, {"Tilt": 90})),
    "undo of a phaser": (changed(server.ma3_store_phaser, "21.40", {"Dimmer": [0, 100]}), undo),
}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = {"universal"}


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    fake, g = handles(), console.lua.globals()
    console.pool.MAtricks = fake.Handle(console, 8, "MAtricks", console.pool)
    set_plain, read_part = g["SetProgPhaser"], g["GetPresetData"]

    def set_prog_phaser(ui, data):
        steps = []
        while data[len(steps) + 1]:
            steps.append(dict(data[len(steps) + 1]))
        if len(steps) < 2:
            return set_plain(ui, data)
        relative = "relative" in steps[0]
        levels = tuple(float(s.pop("relative" if relative else "absolute")) for s in steps)
        more = {"speed": data["speed"] or 1.0, "phase": (data["phase"] or 0) % 360, "measure": 100.0, "steps": steps}
        console._put(console.station.env, ui + (fake.RELATIVE if relative else 0), fake.Value(levels[0], None, True, levels, by_hand=True, more=more))
        f, a = console.channels[ui]
        return console.note_stage(f"SetProgPhaser {f.name} {a}")

    def preset_data(handle, *args):
        if not isinstance(handle, fake.Preset) or not handle._valid:
            return read_part(handle, *args)
        rows = {}
        for name, level in handle.values.items():
            attribute, _, relative = name.partition(" ")
            f = next(f for f in console.fixtures if attribute in f.attributes)
            steps = level if isinstance(level, tuple) else ()
            v = fake.Value(steps[0] if steps else level, None, False, steps, more=getattr(handle, "more", {}).get(name, {}))
            ui = f.channels[f.attributes.index(attribute)]
            rows[ui] = console._row(None if relative else v, v if relative else None, cue=True) | {"ui_channel_index": ui}
        return console.table({**rows, "count": len(rows)})

    g["SetProgPhaser"], g["GetPresetData"] = set_prog_phaser, preset_data


def cue_of(console, no, k):
    seq = console.sequence(int(no))
    return seq, seq and seq.cue(float(k))


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    fake = handles()
    error = fake.CommandError
    if word == "assign" and (m := re.fullmatch(rf"(group|preset|matricks) (\S+) at ({LINE})", rest, re.I)):
        line = find(console, m[3])
        if not line:
            raise error("Object not found")
        source = f"{m[1]} {m[2]}"
        h = next((q for q in console.pool.MAtricks._kids if str(q.no) == m[2]), None) if m[1].lower() == "matricks" else console._known(source)
        if h:  # the trap: without it, it answers OK all the same
            setattr(line, {"group": "selection", "preset": "values", "matricks": "matricks"}[m[1].lower()], h)
            cook(console, line._parent)
        return None
    if word == "store" and (m := re.fullmatch(LINE, rest, re.I)):
        console._asks(text, options)
        if (console.sequence(int(m[1])) or fake.Handle(console))._locked:
            raise error("Cannot Create Object")
        seq = console.sequence(int(m[1])) or console.add_sequence(int(m[1]))
        cue = seq.cue(float(m[2])) or seq.add_cue(float(m[2]))
        part = cue.part(int(m[3])) or cue.add_part(int(m[3]))
        if int(m[4]) > len(part._kids):  # the trap: only ever the next one
            _, Line = make_classes()
            line = Line(console, part)
            line.internal = any(v.active for v in user.env.programmer.values())  # the trap: it takes what is in the programmer
            part._kids.append(line)
        return None
    if word == "store" and "universal" in options and (m := re.fullmatch(r"preset (\d+)\.(\d+)", rest, re.I)):
        console._asks(text, options)
        if console._known(rest):
            raise error("Canceled")
        rows = console._to_store(user, options)
        preset = console.add_preset(f"{m[1]}.{m[2]}", f"Preset {m[2]}", {console.attribute(ui): v.steps or v.level for ui, v in rows.items()})
        preset.more = {console.attribute(ui): v.more for ui, v in rows.items()}
        for ui in rows:
            user.env.programmer[ui].active = False
        return None
    if word == "set" and (m := re.fullmatch(rf'({LINE}) property "(\w+)" "([^"]*)"', rest, re.I)):
        line = find(console, m[1])
        if not line:
            raise error("Object not found")
        if not line._parent.is_locked and not console.quirks.ignore_set:
            line.write(m[6].lower(), m[7])
            cook(console, line._parent)
        return None
    if word == "delete" and re.fullmatch(LINE, rest, re.I):
        console._asks(text, options)
        line = find(console, rest)
        if not line:
            raise error("Object not found")
        line._parent._kids.remove(line)
        line._valid = False
        cook(console, line._parent)
        return None
    if word == "delete" and (gone := re.fullmatch(r"preset \d+\.\d+", rest, re.I) and console._known(rest)):
        console._delete(rest, options, text)
        for part in (p for s in console.pool.Sequences._kids for c in s.cues for p in c._kids if p._kids):
            for line in part._kids:
                line.values = None if line.values is gone else line.values
            cook(console, part)
        return None
    if word == "cook" and (m := re.fullmatch(PART, rest, re.I)):
        console._asks(text, options)
        cue = cue_of(console, m[1], m[2])[1]
        if not cue:
            raise error("Object not found")
        cook_cue(console, cue)
        return None
    if word == "copy" and (m := re.fullmatch(rf"{PART} at {PART}", rest, re.I)):
        console._copy(user, rest, options, text)
        source, target = cue_of(console, m[1], m[2])[1], cue_of(console, m[4], m[5])[1]
        for p in source._kids:
            if (q := target.part(p.no)) and (m[3] is None or p.no == int(m[3])):
                q._kids = [line.copy(q) for line in p._kids]
                # The trap: of two parts that cook the same, only the later one keeps it, also when that is replaced next.
                for other in target._kids:
                    for low, high in ((q, other), (other, q)) if other is not q else ():
                        if low.no < high.no:
                            low.values = {ui: v for ui, v in low.values.items()
                                          if not (v.cooked and ui in high.values and high.values[ui].cooked)}
        return None
    return NotImplemented


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    if m := re.fullmatch(LINE, address, re.I):
        cue = cue_of(console, m[1], m[2])[1]
        part = cue and cue.part(int(m[3]))
        return part._kids[int(m[4]) - 1] if part and 0 < int(m[4]) <= len(part._kids) else None
    return None


def lines(console, seq, cue, part=0):
    """The recipe lines of a part, as values that can be compared."""
    return [(h.selection and h.selection.no, h.values and h.values.name, h.matricks and h.matricks.no, h.enabled,
             {k: v for k, v in h.fields.items() if v is not None}) for h in console.sequence(seq).cue(cue).part(part)._kids]


def cooked(console, seq, cue, part=0):
    """{(fid, attribute): (levels, phase, speed)} of what the recipes made."""
    return {(console.channels[int(ui)][0].ref, console.attribute(ui)): (v.shown, v.more.get("phase"), v.more.get("speed"))
            for ui, v in console.sequence(seq).cue(cue).part(part).values.items() if v.cooked}


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    recipes = {(s.no, c.no, p.no): (lines(console, s.no, c.no / 1000, p.no), cooked(console, s.no, c.no / 1000, p.no))
               for s in console.pool.Sequences._kids if s.no != 9900 for c in s.cues for p in c._kids if p._kids}
    presets = [(p.no, q.no, q.name, json.dumps(q.values, sort_keys=True), json.dumps(getattr(q, "more", {}), sort_keys=True))
               for p in console.pool.PresetPools._kids for q in p._kids]
    return recipes, presets
