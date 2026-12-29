"""
What the simulated console and the general tests need to know about the patch: existing fixtures.

Every fixture of the test show needs one DMX channel, so that nothing overlaps. mode() gives it another mode.
"""

import re

# As modules, because they import this one
import conftest
import fake_ma3

from ma3_mcp import server

FLAGS = {"dmxinvertpan", "dmxinverttilt", "encinvertpan", "encinverttilt", "invert3dpan", "invert3dtilt"}
OFFSETS = {"offsetpan", "offsettilt"}
SWAP = [{"fixtures": "1", "address": "1.002", "dmx_invert_pan": True}, {"fixtures": "2", "address": "1.001", "name": "Back"}]


def edits(*items):
    return [server.PatchEdit(**item) for item in items]


def unlock(console):
    console.global_vars.data["MCP_SETUP"] = "yes"


def swapped(console):
    unlock(console)
    return conftest.call(server.ma3_set_patch, edits(*SWAP))["change_id"]


# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {"ma3_set_patch": [edits({"fixtures": "1", "name": "Front"})], "ma3_find_addresses": ["1"]}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {
    "patch": (unlock, lambda _: conftest.call(server.ma3_set_patch, edits(*SWAP))),
    "undo of a patch": (swapped, lambda change: conftest.call(server.ma3_undo_change, change)),
}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = set()


def mode(console, f, *channels, address=None, own=True):
    """
    Gives a fixture a mode with this many channels for each of its addresses.

    address: "1.001", or "1.001,2.001" for several
    own: it keeps this mode, whatever its type has
    """
    m = fake_ma3.Handle(console, None, f"Mode {channels}", kind="DMXMode")
    ends = [x for n in channels for x in (0, n - 1)]
    m._props["dmxfootprint"] = ",".join(map(str, ends + [-1] * (16 - len(ends))))
    f.ModeDirect, f.channels_per_break, f.own_mode = m, channels, own
    given = (f.patch if address is None else address).split(",")
    for i in range(1, 9):
        f._props[f"break{i}"] = given[i - 1] if i <= min(len(given), len(channels)) else ""
    tell(f)


def tell(f):
    """The property Patch has the addresses of all breaks."""
    f.patch = ",".join(f._props[f"break{i}"] for i in range(1, len(f.channels_per_break) + 1))


def add_multipatch(console, no, main, address):
    f = fake_ma3.Fixture(console, len(console.fixtures), None, "", (), address)
    f.kind, f.no, f.fid = "Fixture", no, None
    f.ToAddr = lambda *_: f"Multipatch {no}"
    console._add(f)
    f._props["multipatchmain"] = main
    return f


def open_patch(console, by_us=False):
    """Somebody opens the patch menu, at the station of the plugin or at another one."""
    console.rig.go(console.station if by_us else console.operator, "ShowData.Patch")


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    add = console._add
    console.patch_menu = fake_ma3.Handle(console, 10, "Patch")
    console.lua.globals().ShowData()._kids.append(console.patch_menu)

    def add_fixture(f):
        add(f)
        if f.kind == "Fixture" and not hasattr(f, "channels_per_break"):
            f._props |= {"note": "", **dict.fromkeys(FLAGS, False), **dict.fromkeys(OFFSETS, 0.0)}
            mode(console, f, 1, own=False)
        return f

    console._add = add_fixture


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    m = re.fullmatch(r'(fixture|multipatch) (\d+) property "(\w+)" "([^"]*)"', rest, re.I) if word == "set" else None
    key = m and m[3].lower()
    if not m or not (key in FLAGS | OFFSETS | {"name", "note"} or re.fullmatch(r"break[1-8]", key)):
        return NotImplemented
    f = find(console, f"{m[1]} {m[2]}") or console.fixture(int(m[2]))
    if not f:
        raise fake_ma3.CommandError("Object not found")
    if console.rig.owner not in (None, user):
        raise fake_ma3.CommandError("Multi user access conflict")
    if key == "name":
        f.name = fake_ma3.clean_name(m[4]) or "Tester"
    elif key == "note":
        f._props[key] = m[4]
    elif key in FLAGS:
        if m[4] not in ("Yes", "No", "1", "0", "Inverted", ""):
            raise fake_ma3.CommandError("Illegal value")
        f._props[key] = m[4] in ("Yes", "1", "Inverted")
    elif key in OFFSETS:
        try:
            f._props[key] = float(m[4])
        except ValueError:
            f._props[key] = 0.0
            raise fake_ma3.CommandError("Illegal value") from None
    else:
        if int(key[-1]) > len(f.channels_per_break):
            raise fake_ma3.CommandError("Illegal property")
        at = re.fullmatch(r"(\d+)\.(\d+)", m[4])
        good = at and 1 <= int(at[1]) <= 1024 and 1 <= int(at[2]) <= 512
        f._props[key] = f"{int(at[1])}.{int(at[2]):03d}" if good else ""  # the trap: a wrong address unpatches
        tell(f)
        if not good and m[4]:
            raise fake_ma3.CommandError("Illegal value")
    return None


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return next((f for f in console.fixtures if address.lower().startswith("multipatch") and f.ToAddr().lower() == address.lower()), None)


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    return {f.index: (f.name, f.patch, *(f._props[key] for key in sorted(FLAGS | OFFSETS | {"note"})))
            for f in console.fixtures if f.kind == "Fixture"}
