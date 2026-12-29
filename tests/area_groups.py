"""What the simulated console and the general tests need to know about groups and presets, as measured on onPC 2.5.1."""

import re
from dataclasses import replace

from ma3_mcp import server

LOOK = [{"fixtures": "1 Thru 3", "values": {"ColorRGB_R": 10, "ColorRGB_G": 20, "ColorRGB_B": 30}}]
FEATURES = {"Dimmer": 1, "Pan": 2, "Tilt": 2, "Color": 4, "Zoom": 6, "XYZ": 2}  # the preset pool of an attribute, by its first letters

# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {
    "ma3_store_group": ["5", "3 + 1"],
    "ma3_store_preset": ["4.12", LOOK],
    "ma3_label_object": ["group", "1", "Movers"],
    "ma3_copy_object": ["group", "1", "5"],
    "ma3_delete_object": ["group", "1"],
}


def _call(function, *args, **options):
    from conftest import call  # that imports the simulated console, and with it this file
    return call(function, *args, **options)


def _later(function, *args, change=False, **options):
    """Runs a tool in a test.   change: only returns the number of the change"""
    def run(_):
        answer = _call(function, *args, **options)
        return answer["change_id"] if change else answer
    return run


def _faults():
    s = server
    plain = {
        "a new group": _later(s.ma3_store_group, "5", "3 + 1", "Two"),
        "more in a group": _later(s.ma3_store_group, "2", "3 + 1", override=True),
        "a new preset": _later(s.ma3_store_preset, "4.12", LOOK, "Night"),
        "another preset": _later(s.ma3_store_preset, "4.1", LOOK, override=True),
        "a colored group": _later(s.ma3_label_object, "group", "1", "Movers", "#FF8000"),
        "a copy of a preset": _later(s.ma3_copy_object, "preset", "4.1", "4.12", "Copy"),
        "a copy over a group": _later(s.ma3_copy_object, "group", "1", "2", override=True),
        "delete a preset": _later(s.ma3_delete_object, "preset", "4.1", override=True),
    }
    undone = {
        "undo of a new group": (s.ma3_store_group, ("5", "3 + 1"), {}),
        "undo of another preset": (s.ma3_store_preset, ("4.1", LOOK), {"override": True, "name": "Other"}),
        "undo of a deleted preset": (s.ma3_delete_object, ("preset", "4.1"), {"override": True}),
        "undo of a color": (s.ma3_label_object, ("group", "1", "Movers", "#FF8000"), {}),
    }
    out = {name: (None, tool) for name, tool in plain.items()}
    for name, (function, args, options) in undone.items():
        out[name] = _later(function, *args, change=True, **options), lambda change: _call(s.ma3_undo_change, change)
    return out


# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS = _faults()
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = {"selective", "global", "universal", "gridmergemode"}


# ---- the objects ------------------------------------------------------------------------


def _classes():
    """They need fake_ma3, and that imports this file."""
    from fake_ma3 import Handle, Preset

    class Pooled(Handle):
        """A group, a preset or an appearance: a name that MA3 makes when nobody gave one, and what uses it."""

        Appearance = None

        def ToAddr(self):
            return f"{self.kind} {_ref(self)}"

        @property
        def given(self):
            return "" if self.name == f"{self.kind} {self.no}" else self.name

        def GetReferences(self):
            show = self._show
            parts = [p for s in show.pool.Sequences._kids for c in s.cues for p in c._kids]
            presets = [p for pool in show.pool.PresetPools._kids for p in pool._kids]
            out = [p for p in parts if any(v.preset is self for v in p.values.values())]
            out += [r for h in [*parts, *presets] for r in h._kids if self in (r.group, r.preset)]
            out += [e for page in show.pool.Pages._kids for e in page._kids if e.target is self]
            return show.table(out)

    class Group(Pooled):
        kind = "Group"
        grid = None  # {patch index: (x, y, z)}

        def places(self):
            return self.grid if self.grid is not None else {self._show.fixture(f).index: (x, 0, 0) for x, f in enumerate(self.fids)}

        def fill(self, grid):
            self.grid = grid
            self.fids = [self._show.fixtures[sf].ref for sf in sorted(grid, key=lambda sf: grid[sf][::-1])]

        def _property(self, key):
            if key == "selectiondata":
                # The trap: the list is sorted by the patch. The order of the group is only in the grid.
                places = sorted(self.places().items())
                return (self._show.table([{"sf_index": sf, "grid": dict(zip("xyz", at))} for sf, at in places]),) * 3
            return super()._property(key)

    class StoredPreset(Pooled, Preset):
        """data: {place: (value, 1 for this fixture, 2 for all of its type or 3 for all)}"""

        data = None

        def rows(self):
            if self.data is None:  # from Show.add_preset
                out, show = {}, self._show
                for name, level in self.values.items():
                    who = [f for f in show.fixtures if name.partition(" ")[0] in f.attributes and (self.fixtures is None or f.owner.fid in self.fixtures)]
                    for f in who if self.fixtures is not None else who[:1]:
                        steps = tuple(map(float, level)) if isinstance(level, tuple) else ()
                        out[show.ui(f.ref, name)] = _value(steps[0] if steps else float(level), steps), 1 if self.fixtures is not None else 3
                return out
            return self.data

        def gives(self, place):
            rows, show = self.rows(), self._show
            f, name = show.channels[int(place)][0], show.attribute(place)
            if place in rows:
                return rows[place][0]
            same = [(show.channels[int(ui)][0], v, scope) for ui, (v, scope) in rows.items() if show.attribute(ui) == name]
            cell = f.no if f.is_cell else None
            return next((v for g, v, scope in same if scope == 2 and (g.no if g.is_cell else None) == cell), None) or next(
                (v for g, v, scope in same if scope == 3), None)

        def _property(self, key):
            if key == "storeddata":
                text = "/".join({1: "Selective", 2: "Global", 3: "Universal"}[scope] for scope in sorted({scope for _, scope in self.rows().values()}))
                return (text,) * 3
            return super()._property(key)

    class Appearance(Pooled):
        kind = "Appearance"

    class Recipe(Handle):
        kind = "StandardRecipe"
        group = preset = None

    return Group, StoredPreset, Appearance, Recipe


def _value(level, steps=()):
    from fake_ma3 import Value
    return Value(level, None, False, steps)


def _ref(h):
    return f"{h._parent.no}.{h.no}" if h.kind == "Preset" else str(h.no)


def _refused(text):
    from fake_ma3 import CommandError
    return CommandError(text)


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    from fake_ma3 import Handle, Value
    group_class, preset_class, appearance_class, recipe_class = _classes()
    console.group_class, console.preset_class, console.appearance_class = group_class, preset_class, appearance_class
    add_group, add_preset, update = console.add_group, console.add_preset, console.update_preset
    g = console.lua.globals()

    fixtures = console._fixtures

    def backwards(item):
        """10 Thru 1 selects them in that order."""
        m = re.fullmatch(r"(\d+) thru (\d+)", item, re.I)
        return fixtures(f"{m[2]} Thru {m[1]}")[::-1] if m and int(m[1]) > int(m[2]) else fixtures(item)

    console._fixtures = backwards

    def new_group(no, name, fids):
        add_group(no, name, fids)
        h = console.pool.Groups._kids[-1]
        h.__class__ = group_class
        h.name = name or f"Group {no}"
        h._props["mode"] = "None"

    def new_preset(ref, name, values, fixtures=None):
        h = add_preset(ref, name, values, fixtures)
        h.__class__ = preset_class
        h.name = name or f"Preset {h.no}"
        h._props["presetmode"] = "Universal" if fixtures is None else "Selective"
        return h

    def updated(ref, values):
        update(ref, values)
        console._find(f"Preset {ref}").data = None

    def apply(env, preset, attributes=None):
        done = []
        for i in console._with_cells(env.selection):
            for ui in console.fixtures[i].channels:
                for place in (ui, ui + 0.5):
                    v = preset.gives(place)
                    if v and (attributes is None or console.channels[ui][1] in attributes):
                        console._put(env, place, Value(v.level, preset, steps=v.steps))
                        done.append(place)
        console._displace(env, done)

    def add_recipe(sequence, cue, group, preset):
        """A recipe in the first part of a cue. MA3 works out its values again whenever the group or the preset changes."""
        part = console.sequence(sequence).cue(cue).part(0)
        r = recipe_class(console, 1, "", part)
        r.group, r.preset = console._find(f"Group {group}"), console._find(f"Preset {preset}")
        part._kids.append(r)
        _cook(console)

    console.add_group, console.add_preset, console.update_preset, console._apply_preset = new_group, new_preset, updated, apply
    console.add_recipe, console.linked = add_recipe, {}
    for pool in console.pool.PresetPools._kids:
        pool._props["presetmode"] = {1: "Universal", 4: "Universal"}.get(pool.no, "Selective")
    show_data = g["ShowData"]()
    console.appearances = show_data.Appearances = Handle(console, name="Appearances", parent=show_data)
    console.appearances._kids = [appearance_class(console, no, name, console.appearances) for no, name in ((1, "Plain"), (3, "Warm"))]

    preset_data, attribute = g["GetPresetData"], g["GetAttributeByUIChannel"]

    def data(handle, *args):
        if not isinstance(handle, preset_class):
            return preset_data(handle, *args)
        if console.quirks.values_unreadable or not handle._valid:
            return None
        rows = handle.rows()
        out = {ui: console._row(*(rows.get(place, (None,))[0] for place in (ui, ui + 0.5)), cue=True)
               | {"ui_channel_index": ui, "pm": max(rows.get(place, (0, 0))[1] for place in (ui, ui + 0.5))} for ui in {int(place) for place in rows}}
        return console.table({**out, "count": len(out)})

    def attribute_of(ui):
        h = attribute(ui)
        no = next(no for start, no in FEATURES.items() if h.name.startswith(start))
        h.Feature = Handle(console, 1, h.name, Handle(console, no, "Feature group"))
        return h

    def first():
        return (console.station.env.selection[0], 0, 0, 0) if console.station.env.selection else None

    def following(index):
        s = console.station.env.selection
        i = s.index(index) + 1
        return (s[i], i, 0, 0) if i < len(s) else None

    g["GetPresetData"], g["GetAttributeByUIChannel"], g["SelectionFirst"], g["SelectionNext"] = data, attribute_of, first, following


# ---- the commands -----------------------------------------------------------------------


def _parts(console):
    return [p for s in console.pool.Sequences._kids for c in s.cues for p in c._kids]


def _remember(console):
    """What each value of a cue was linked to first: a value of its own fixture, or one for many."""
    for part in _parts(console):
        for ui, v in part.values.items():
            if v.preset:
                console.linked.setdefault((id(part), ui, id(v.preset)), v.preset.rows().get(ui, (None, 0))[1])


def _cook(console):
    """What follows a preset or a group gets its values. A recipe without one of them has none."""
    from fake_ma3 import Value
    for part in _parts(console):
        for ui, v in part.values.items():
            # The traps: a cue keeps what the preset does not have any more, with the link. And what was linked to
            # a value of its own fixture does not take one that is for many.
            new = v.preset and v.preset.gives(ui)
            if new and (ui in v.preset.rows() or console.linked.get((id(part), ui, id(v.preset))) != 1):
                v.level, v.steps = new.level, new.steps
        if part._kids:
            part.values = {ui: v for ui, v in part.values.items() if not v.cooked}
        for r in part._kids:
            for sf in console._with_cells(r.group.places()) if r.group and r.preset else ():
                for ui in console.fixtures[sf].channels:
                    if v := r.preset.gives(ui):
                        part.values[ui] = Value(v.level, r.preset, False, v.steps, cooked=True)


def _later_cook(console, frames):
    """The trap: the preset has its new values at once, but the cues follow a few frames later."""
    console.next_frame.append(lambda: _later_cook(console, frames - 1) if frames else _cook(console))


def _pool(console, kind, ref):
    if kind == "preset":
        return next((p for p in console.pool.PresetPools._kids if p.no == int(ref.split(".")[0])), None)
    return console.pool.Groups if kind == "group" else console.appearances


def _object(console, kind, ref):
    pool = _pool(console, kind, ref)
    return next((h for h in pool._kids if h.no == int(ref.split(".")[-1])), None) if pool else None


def _new(console, kind, ref):
    no = int(ref.split(".")[-1])
    if kind == "group":
        console.add_group(no, "", [])
    elif kind == "preset":
        console.add_preset(ref, "", {}, [])
    else:
        console.appearances._kids.append(console.appearance_class(console, no, f"Appearance {no}", console.appearances))
    return _object(console, kind, ref)


def _call_it(h, name):
    """The trap: a name that another object of the pool has gets a number."""
    from fake_ma3 import clean_name
    name = clean_name(name)
    others = {k.name for k in h._parent._kids if k is not h}
    n = 1
    while name and (name if n == 1 else f"{name}#{n}") in others:
        n += 1
    h.name = f"{name}#{n}" if n > 1 else name or f"{h.kind} {h.no}"


def _store_group(console, user, h, options):
    chosen = {sf: (x, 0, 0) for x, sf in enumerate(user.env.selection)}
    was = h.places()
    if "remove" in options:
        h.fill({sf: at for sf, at in was.items() if sf not in chosen})
    elif "merge" in options and was:
        # The trap: a fixture that is in the group already moves to the end as well.
        end = max(x for x, _, _ in was.values()) + 1
        h.fill(was | {sf: (end + x, 0, 0) for sf, (x, _, _) in chosen.items()})
    else:
        h.fill(chosen)


def _store_preset(console, user, h, options):
    pool = h._parent.no
    taken = console._to_store(user, options)
    # The trap: a pool takes only its own attributes, and an empty preset is stored without a word.
    rows = {ui: v for ui, v in taken.items() if pool > 20 or next(
        no for start, no in FEATURES.items() if console.attribute(ui).startswith(start)) == pool}
    scope = next((n for n, name in enumerate(("selective", "global", "universal"), 1) if name in options), 1)
    old = {} if "overwrite" in options else dict(h.rows())
    if "remove" in options:
        h.data = {ui: row for ui, row in old.items() if ui not in rows}
    else:
        new, given = {}, {}
        for ui, v in rows.items():
            f = console.channels[int(ui)][0]
            key = console.attribute(ui), scope == 2 and f.is_cell and f.no
            old.pop(ui, None)
            v = _value(v.level, v.steps)
            if scope == 1:
                new[ui] = v, 1
            elif key not in given:
                given[key], new[ui] = v, (v, scope)
            elif scope == 2 and given[key] != v:
                new[ui] = v, 1  # and a universal preset just forgets it
        h.data = old | new
    if rows or "overwrite" in options:
        h._props["presetmode"] = ("Selective", "Global", "Universal")[scope - 1]
    for ui in taken:
        if ui in user.env.programmer:
            user.env.programmer[ui].active = False


def _set(console, h, name, value):
    if console.quirks.ignore_set:
        return
    if name == "name":
        _call_it(h, value)
    elif name == "appearance":
        h.Appearance = next((a for a in console.appearances._kids if value in (str(a.no), a.name)), None)
    else:
        h._props[name] = value


OBJECT = r"(group|appearance) (\d+)|(preset) (\d+\.\d+)"


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    m = re.match(OBJECT, rest, re.I)
    if not m or word not in ("store", "copy", "move", "delete", "set"):
        return NotImplemented
    kind, ref = (m[1] or m[3]).lower(), m[2] or m[4]
    h, more = _object(console, kind, ref), rest[m.end():]
    if word != "set":
        console._asks(text, options)
        _remember(console)
    if h and h._locked and word != "copy":
        raise _refused("Object locked")
    if word == "store":
        if h and kind != "appearance" and not {"merge", "overwrite", "remove"} & set(options):
            console.popups.append("store mode not given: " + text)
        h = h or _new(console, kind, ref)
        if kind != "appearance":
            {"group": _store_group, "preset": _store_preset}[kind](console, user, h, options)
    elif word == "set":
        p = re.fullmatch(r' property "(\w+)" "([^"]*)"', more, re.I)
        if not h or not p:
            raise _refused("Object not found")
        _set(console, h, p[1].lower(), p[2])
    elif word == "delete":
        if not h:
            raise _refused("Object not found")
        h._parent._kids.remove(h)
        h._valid = False
        for part in _parts(console):
            for v in part.values.values():
                v.preset = None if v.preset is h and not v.cooked else v.preset
            for r in part._kids:
                r.group, r.preset = (None if x is h else x for x in (r.group, r.preset))
    else:
        t = re.fullmatch(r" at (?:" + OBJECT + ")", more, re.I)
        if not h or not t:
            raise _refused("Illegal source list")
        to = t[2] or t[4]
        there = _object(console, kind, to)
        if word == "move":
            assert not there, "the console would push what is there to the next place"
            pool = _pool(console, kind, to)
            h._parent._kids.remove(h)
            pool._kids.append(h)
            named, h._parent, h.no = h.given, pool, int(to.split(".")[-1])
            h.name = named or f"{h.kind} {h.no}"
        else:
            if there and "overwrite" not in options:
                console.popups.append("copy mode not given: " + text)
            there = there or _new(console, kind, to)
            # A copy brings name, appearance and note along, but no links.
            if h.given or there.given:
                _call_it(there, h.given)
            there.Appearance, there._props = h.Appearance, dict(h._props)
            if kind == "group":
                there.fill(dict(h.places()))
            else:
                there.data = {ui: (replace(v), scope) for ui, (v, scope) in h.rows().items()}
                if console.quirks.copy_drops and there.data:
                    there.data.popitem()
    if word in ("delete", "move"):
        _cook(console)
    else:
        _later_cook(console, 3)
    return None


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    m = re.fullmatch(r"appearance (\d+)", address, re.I)
    return _object(console, "appearance", m[1]) if m else None


def look(console):
    """Everything that the tools of this area can change, to compare before and after. Without the backups."""
    pools = [console.pool.Groups, *console.pool.PresetPools._kids]
    mine = [(p.no, h) for p in pools for h in p._kids if not h.name.startswith("MCP Backup")]
    return [(pool, h.no, h.name, h.Appearance and h.Appearance.no, h._props.get("presetmode"),
             sorted(h.places().items()) if h.kind == "Group" else sorted((ui, v.shown, scope) for ui, (v, scope) in h.rows().items()))
            for pool, h in sorted(mine, key=lambda x: (x[0], x[1].no))] + [(a.no, a.name) for a in console.appearances._kids]
