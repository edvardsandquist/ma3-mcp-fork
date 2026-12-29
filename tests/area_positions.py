"""What the simulated console and the general tests need to know about fixture positions in 3D."""

import json
import math
import re

from ma3_mcp import server


def run(tool, *args, **kwargs):
    return json.loads(tool(*args, **kwargs))


def moved(_):
    return run(server.ma3_set_positions, [{"fixtures": "1 Thru 3", "x": 1, "rot_x": -30}])["change_id"]


# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {
    "ma3_set_positions": [[{"fixtures": "1", "x": 1}]],
    "ma3_arrange_fixtures": ["1 Thru 3", "line", [0, 0, 0], [1, 0, 0]],
}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {
    "positions": (None, lambda _: run(server.ma3_set_positions, [{"fixtures": "1 Thru 2", "x": 2, "z": 5}, {"fixtures": "101", "rot_z": 90}])),
    "arrange": (None, lambda _: run(server.ma3_arrange_fixtures, "1 Thru 3", "line", start=[1, 2, 3], end=[5, 2, 3])),
    "undo of positions": (moved, lambda change: run(server.ma3_undo_change, change)),
}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = set()

PLACES = ("posx", "posy", "posz", "rotx", "roty", "rotz")


class Length(float):
    """Meters. MA3 shows millimeters."""

    def __str__(self):
        return f"{float(self):.3f}"


class Angle(float):
    """Degrees. MA3 fills them up with spaces, and keeps them between -180 and 180."""

    def __str__(self):
        return f"{float(self):7.2f}"


def quaternion(x, y, z):
    x, y, z = (math.radians(v) / 2 for v in (x, y, z))
    sx, cx, sy, cy, sz, cz = math.sin(x), math.cos(x), math.sin(y), math.cos(y), math.sin(z), math.cos(z)
    return cz * cy * sx - sz * sy * cx, cz * sy * cx + sz * cy * sx, sz * cy * cx - cz * sy * sx, cz * cy * cx + sz * sy * sx


def turn(f, x, y, z, w):
    """The trap: MA3 keeps a quaternion and reads the angles from it, with y from -90 to 90."""
    up = max(-1, min(1, 2 * (w * y - z * x)))
    if abs(up) > 0.99999:  # x and z are the same turn then
        angles = 0, math.copysign(90, up), math.degrees(-2 * math.copysign(1, up) * math.atan2(x, w))
        angles = *angles[:2], (angles[2] + 180) % 360 - 180
    else:
        angles = (math.degrees(math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y))), math.degrees(math.asin(up)),
                  math.degrees(math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))))
    f._props.update(zip(PLACES[3:], map(Angle, angles)), rotdirect=",".join(f"{v:.6f}" for v in (x, y, z, w)))


def put(console, fid, **values):
    """Somebody moves a fixture at the console: posx=1, rotz=90"""
    f = console.fixture(fid)
    f._props.update({key: Length(v) for key, v in values.items() if key.startswith("pos")})
    turn(f, *quaternion(*(values.get(key, f._props[key]) for key in PLACES[3:])))


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    add, add_group = console._add, console.add_group

    def add_placed(f):
        if not f.is_cell:  # the trap: a cell has no position, there is no value at all
            f._props.update({**dict.fromkeys(PLACES[:3], Length()), "idtype": "Fixture", "multipatchcount": 0})
            turn(f, 0, 0, 0, 1)
        return add(f)

    def add_listed(no, name, fids):
        add_group(no, name, fids)
        group = console.pool.Groups._kids[-1]
        group._props.setdefault("selectiondata", console.table([{"sf_index": console.fixture(fid).index} for fid in fids]))

    console._add, console.add_group = add_placed, add_listed


def command(console, user, word, rest, options, text):
    """Set Fixture 1 Property "PosX" "2.5". What is no number is taken for one as far as it goes, and 1e-05 is 1."""
    m = re.fullmatch(r'fixture (\d+) property "(pos[xyz]|rotdirect)" "([^"]*)"', rest, re.I) if word == "set" else None
    if not m:
        return NotImplemented
    f, key, number = console.fixture(m[1]), m[2].lower(), re.match(r"-?\d+(\.\d+)?", m[3])
    if not f:
        return "Illegal object"
    if f._locked:
        return "Object locked"
    if number and key == "rotdirect":
        turn(f, *map(float, m[3].split(",")))
    elif number:
        f._props[key] = Length(number[0])
    return "OK"


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return None


def places(console):
    """{fixture: (x, y, z, rot x, rot y, rot z)}"""
    return {f.fid: tuple(round(float(f._props[key]), 3) for key in PLACES) for f in console.fixtures if not f.is_cell}


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    return places(console)
