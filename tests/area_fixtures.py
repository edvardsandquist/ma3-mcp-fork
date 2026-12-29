"""What the simulated console and the general tests need to know about the patch: adding and deleting fixtures.

Measured on onPC 2.5.1: MA3 changes a copy of the patch. The first ChangeDestination opens it, for one user at a
time, and ChangeDestination Root puts it in the place of the old one. All handles are new then, and everything
behind a deleted fixture gets other numbers.
"""

import copy
import json

import area_patch

from ma3_mcp import server

LIBRARY = {"ayrton@alienpix.xml": ("Alienpix", "Ayrton", [("Basic", 52)])}
TYPES = [("Spot", "Generic", [("Default", 1)]), ("PAR", "Generic", [("Default", 1)]), ("Bar", "Generic", [("Default", 1)]),
         ("Aura", "Martin", [("Standard", 14), ("Extended", 25)]), ("Truss", "Set", [("Default", 0)])]
CONFLICT = "Multi user access conflict"

# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {
    "ma3_import_fixture_type": ["ayrton@alienpix.xml"],
    "ma3_add_fixtures": ["Aura", 2, 301, "", "Standard"],
    "ma3_delete_fixtures": ["5"],
}


def unlock(console):
    console.global_vars.data["MCP_SETUP"] = "yes"


def add(**more):
    return json.loads(server.ma3_add_fixtures("Aura", 2, 301, "3.001", mode="Standard", **more))


def added(console):
    unlock(console)
    return add()["change_id"]


def imported(console):
    unlock(console)
    return json.loads(server.ma3_import_fixture_type("ayrton@alienpix.xml"))["change_id"]


def undo(change):
    return json.loads(server.ma3_undo_change(change))


# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {
    "add fixtures": (unlock, lambda _: add()),
    "delete fixtures": (unlock, lambda _: json.loads(server.ma3_delete_fixtures("9 + 104", override=True))),
    "import a fixture type": (unlock, lambda _: json.loads(server.ma3_import_fixture_type("ayrton@alienpix.xml"))),
    "undo of added fixtures": (added, undo),
    "redo of added fixtures": (lambda console: undo(added(console))["change_id"], undo),
    "undo of an imported type": (imported, undo),
}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = set()


class Rig:
    """The patch in use, and the copy that somebody has open."""

    def __init__(self, console):
        from fake_ma3 import Fixture, Handle

        class Patched(Handle):
            """Something in the patch."""

            def Append(self, *_):
                return console.rig.append(self)

            def Set(self, name, value, *_):
                self.change(name, value)

        self.console, self.Handle, self.Fixture = console, Patched, Fixture
        self.types = [self.type(*t) for t in TYPES]
        self.layers, self.classes = ["Floor", "Truss"], ["Wash"]
        self.owner = self.copy = None  # who has the patch open, and what
        self.path = []  # where the commands of that user go
        self.lost = []  # what that user changes in the live patch meanwhile: it is lost when the copy takes its place
        self.live = self.build("LivePatch", 9)

    @staticmethod
    def type(name, manufacturer, modes):
        return {"name": name, "manufacturer": manufacturer, "modes": modes}

    def branch(self, name, parent, no, kind=None):
        h = self.Handle(self.console, no, name, parent, kind or name)
        if parent is not None:
            parent._kids.append(h)
        return h

    def build(self, name, no):
        """Handles for all of the patch, as it is now."""
        patch = self.branch(name, None, no, "Patch")
        for key, names in (("Layers", self.layers), ("Classes", self.classes)):
            setattr(patch, key, self.branch(key, patch, key))
            for i, n in enumerate(names, 1):
                self.branch(n, getattr(patch, key), i, key)
        patch.FixtureTypes = self.branch("FixtureTypes", patch, 6)
        for t in self.types:
            self.add_type(patch, t)
        patch.Stages = self.branch("Stages", patch, 7)
        stage = self.branch("Stage 1", patch.Stages, 1, "Stage")
        stage.Fixtures = self.branch("Fixtures", stage, 2)

        def look(f, parent):
            node = self.node(parent, f.fid, f.name, f.patch, self.mode(patch, self.type_of(f)), f._props)
            node.source = f
            for c in f._kids:
                look(c, node)

        for f in self.console.fixtures:
            if f._parent is None:
                look(f, stage.Fixtures)
        return patch

    def add_type(self, patch, t):
        h = self.branch(t["name"], patch.FixtureTypes, len(patch.FixtureTypes._kids) + 1, "FixtureType")
        h.data, h._props["manufacturer"], h._props["used"] = t, t["manufacturer"], sum(self.type_of(f)[0] == t["name"] for f in self.console.fixtures)
        h.DMXModes = self.branch("DMXModes", h, 6)
        for i, (name, size) in enumerate(t["modes"], 1):
            m = self.branch(name, h.DMXModes, i, "DMXMode")
            m.patch, m.type, m.size = patch, h, size
            m.DMXFootprint = self.console.table([{"size": size, "valid": size > 0}, {"size": 0, "valid": False}])
            m._props["dmxfootprint"] = ",".join(map(str, ([0, size - 1] if size else []) + [-1] * (14 if size else 16)))

    def node(self, parent, fid, name, address, mode, props=None):
        h = self.branch(name, parent, fid or len(parent._kids) + 1, "Fixture")
        h.fid, h.patch, h.source, h.ModeDirect, h._props = fid, address, None, mode, dict(props or {})
        return h

    def type_of(self, f):
        """(type, mode) of a fixture. What build_show() made goes by its first name."""
        if not hasattr(f, "made_of"):
            f.made_of = (f.name.split() or ["?"])[0], "Default"
        return f.made_of

    @staticmethod
    def mode(patch, made_of):
        return next((m for t in patch.FixtureTypes._kids for m in t.DMXModes._kids if (t.name, m.name) == made_of), None)

    def patch(self):
        self.live._props["owned"] = "Yes" if self.owner else "No"
        return self.copy if self.owner is self.console.station else self.live

    def here(self):
        """The object that the commands of the station go to."""
        h = self.copy
        for step in self.path if self.owner is self.console.station else ():
            h = step(h)
        return h if self.owner is self.console.station else self.Handle(self.console, "", "Root")

    def go(self, user, rest):
        rest = rest.replace('"', "")
        if rest == "Root":
            if self.owner is user:
                self.close()
            return "OK"
        if rest == "ShowData.Patch":
            if self.owner not in (None, user):
                return CONFLICT
            self.owner, self.copy, self.path = user, self.build("Patch", 10), []
            self.console.patch_menu._kids = self.copy._kids
            return "OK"
        if self.owner is not user:
            return "Failed"
        if rest == "Stages.1.Fixtures":
            self.path.append(lambda h: h.Stages._kids[0].Fixtures)
        elif rest == "FixtureTypes":
            self.path.append(lambda h: h.FixtureTypes)
        elif rest.isdigit():
            self.path.append(lambda h: h._kids[int(rest) - 1])
        else:
            return "Failed"
        return "OK"

    def add(self, _):
        """AddFixtures crashed the real console most of the time, in whatever way it was called."""
        self.console.frozen.append("AddFixtures")

    def append(self, parent):
        """Append() for a list of fixtures. It checks nothing: a used ID is dropped, a used address is patched twice."""
        h = self.node(parent, None, "Fixture", "", None, {"posx": "0.000"})

        def change(name, value):
            if name == "ModeDirect":
                h.ModeDirect = value
            elif name == "FID":
                h.fid = None if any(k.fid == int(value) for k in parent._kids) else int(value)
            elif name == "Name":
                h.name = value
            elif name == "Patch":
                h.patch = value
            elif value in {"Layer": self.layers, "Class": self.classes}[name]:
                h._props[name.lower()] = value

        h.change = change
        return h

    def edited(self, f, user):
        """To be called before a command changes a fixture in the live patch."""
        from fake_ma3 import CommandError
        if self.owner not in (None, user):
            raise CommandError(CONFLICT)
        if self.owner:
            self.lost.append((f, f.name, f.patch, dict(f._props)))

    def close(self):
        """The copy takes the place of the patch."""
        console, patch = self.console, self.copy
        for f, name, address, props in reversed(self.lost):
            f.name, f.patch, f._props = name, address, props
        self.lost = []
        self.owner, self.copy = None, None
        console.patch_menu._kids = []
        self.types = [h.data for h in patch.FixtureTypes._kids]
        old, old_channels = console.fixtures, console.channels
        console.fixtures, console.channels, new_ui, new_sf, new_of = [], [], {}, {}, {}

        def take(node, parent):
            f = node.source
            if f:
                g = copy.copy(f)
                g._kids, g._parent, f._valid = [], parent, False
            else:
                g = self.Fixture(console, 0, node.fid, node.name, ("Dimmer", "Pan", "Tilt") if node.ModeDirect.size else (), node.patch, parent)
                g._props, g.made_of = node._props, (node.ModeDirect.type.name, node.ModeDirect.name)
            g.index = g.SubfixtureIndex = len(console.fixtures)
            before, g.channels = (f.channels if f else []), []
            console._add(g)
            if not f:
                area_patch.mode(console, g, *[node.ModeDirect.size] * (node.ModeDirect.size > 0), own=False)
            new_ui.update(zip(before, g.channels))
            if f:
                new_sf[f.index], new_of[id(f)] = g.index, g
            for c in node._kids:
                take(c, g)

        for node in patch.Stages._kids[0].Fixtures._kids:
            take(node, None)
        for f in old:
            f._valid = False
        for g in console.fixtures:
            if main := g._props.get("multipatchmain"):
                g._props = g._props | {"multipatchmain": new_of[id(main)]}

        def moved(rows):
            return {new_ui[int(ui)] + ui % 1: v for ui, v in rows.items() if int(ui) in new_ui}

        for s in console.pool.Sequences._kids:
            for part in (p for c in s.cues for p in c._kids):
                part.values = moved(part.values)
        for env in console.environments() + console.environments("Preview"):
            env.programmer, env.times = moved(env.programmer), moved(env.times)
            env.selection = [new_sf[i] for i in env.selection if i in new_sf]
        gone = [ui for ui in console._stage if ui not in new_ui]
        console._stage = moved(console._stage)
        if gone:
            console.stage_changes.append(f"{len(gone)} channels are gone, from {old_channels[gone[0]][0].name} on")
        fids = {f.fid for f in console.fixtures}
        for g in console.pool.Groups._kids:
            g.fids = [fid for fid in g.fids if fid in fids]
            g.grid = g.grid and {new_sf[i]: at for i, at in g.grid.items() if i in new_sf}
        for preset in (p for pool in console.pool.PresetPools._kids for p in pool._kids):
            preset.data = preset.data and moved(preset.data)
        console.linked = {(part, new_ui[int(ui)] + ui % 1, preset): scope for (part, ui, preset), scope in console.linked.items() if int(ui) in new_ui}
        self.live = self.build("LivePatch", 9)

    def refresh(self):
        """What the handles of fixtures and groups also have."""
        console = self.console
        for f in console.fixtures:
            if found := self.mode(self.live, self.type_of(f)):
                f.FixtureType, f._props["mode"] = found.type, f"{found.no} {found.name}"
                f.ModeDirect = f.ModeDirect if f.own_mode else found


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    g = console.lua.globals()
    rig, lua_data = Rig(console), g["ShowData"]()
    console.rig = rig
    count = g["GetSubfixtureCount"]

    def patch():
        if rig.owner is not console.station:
            rig.live = rig.build("LivePatch", 9)
            rig.refresh()
        return rig.patch()

    def subfixture_count():
        patch()
        return count()

    def command_object():
        h = console.Handle(console)
        h.Destination = rig.here()
        return h

    console.data_pools = lua_data.DataPools = rig.branch("DataPools", None, 3)
    console.data_pools._kids = [console.pool]
    layout = rig.branch("Stage", rig.branch("Layouts", None, 1), 1, "Layout")
    for i, name in enumerate(["Spot 1", "Spot 2", "PAR 101"], 1):
        rig.branch(name, layout, i, "Element")._props = {"assigntype": "Fixture", "object": name}
    console.pool.Layouts = layout._parent
    console.Handle = rig.Handle
    g["Patch"], g["GetSubfixtureCount"], g["CmdObj"], g["AddFixtures"] = patch, subfixture_count, command_object, rig.add
    g["CheckFIDCollision"] = lambda fid, *_: console.fixture(fid) is None
    g["CheckDMXCollision"] = lambda mode, address, *_: all(n.patch != address for n in rig.patch().Stages._kids[0].Fixtures._kids)
    g["GetPath"] = lambda kind: kind
    g["DirList"] = lambda path, wanted: console.table([{"name": name} for name in LIBRARY] if path == "user" else [])
    console.lua.execute('Enums.PathType = { FixtureLibrary = "MA", UserFixtures = "user" }')


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    rig = console.rig
    if word == "changedestination":
        return rig.go(user, rest)
    if word == "delete" and rest.isdigit():
        here, i = rig.here(), int(rest) - 1
        if rig.owner is not user or i >= len(here._kids):
            return "Object not found"
        if here.name == "FixtureTypes" and here._kids[i]._props["used"]:
            return "Failed"
        gone = here._kids.pop(i)
        if source := getattr(gone, "source", None):  # the trap: its multipatch fixtures go along
            here._kids = [h for h in here._kids if h._props.get("multipatchmain") is not source]
        return "OK"
    if word == "delete" and rest.lower().startswith("fixture "):
        return "Failed"
    if word == "import" and rest.startswith("Library "):
        file = rest.split('"')[1]
        if rig.here().name != "FixtureTypes" or file not in LIBRARY:
            return "Object not found"
        rig.add_type(rig.copy, rig.type(*LIBRARY[file]))
        return "OK"
    return NotImplemented


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return None


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    rig = console.rig
    return ([(f.ref, f.name, f.patch, rig.type_of(f)) for f in console.fixtures], [t["name"] for t in rig.types], rig.owner and rig.owner.name,
            [(g.no, list(getattr(g, "fids", ()))) for g in console.pool.Groups._kids])
