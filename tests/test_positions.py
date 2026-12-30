"""Fixture positions in 3D."""

import math

import pytest
from area_patch import open_patch
from area_positions import places, put
from conftest import call, error
from fake_ma3 import SPOT, XYZ

from ma3_mcp import server


def at(console, *fids):
    now = places(console)
    return [now[fid][:3] for fid in fids]


# ---- reading ----------------------------------------------------------------------------


def test_read(console):
    put(console, 1, posx=-2, posy=3, posz=6, rotx=-26)
    put(console, 2, posx=2, posy=3, posz=6)
    console.commands.clear()
    r = call(server.ma3_get_positions, "Group 1")
    assert r["positions"][:2] == [
        {"name": "Spot 1", "fixture": 1, "rot_x": -26, "x": -2, "y": 3, "z": 6}, {"name": "Spot 2", "fixture": 2, "x": 2, "y": 3, "z": 6}]
    assert r["count"] == 10
    assert r["no_position_yet"] == {"count": 8, "fixtures": "3 Thru 10"}
    assert (r["lowest"], r["highest"]) == ({"x": -2, "y": 3, "z": 6}, {"x": 2, "y": 3, "z": 6})
    assert "to the back" in r["axes"]
    assert console.commands == []  # the selection of the user stays


def test_read_all(console):
    assert call(server.ma3_get_positions)["count"] == 15


def test_the_order_of_a_selection(console):
    def order(text):
        return [p["fixture"] for p in call(server.ma3_get_positions, text)["positions"]]

    assert order("5 Thru 2 + 101 + 3") == [5, 4, 3, 2, 101]
    assert order("Group 2 + Group 40") == [101, 102, 103, 104, 1]
    assert order("Group 1 Thru 2 - Fixture 3 Thru 10") == [1, 2, 101, 102, 103, 104]
    assert order("103 Thru") == [103, 104, 201]
    console.add_group(5, "Mixed", [3, 101, 1])  # a group keeps the order in which its fixtures were selected
    assert order("Group 5") == [3, 101, 1]


def test_fixtures_in_a_grouping_fixture(console):
    """MA3 turns and moves what is in it together with it."""
    truss = console.add_fixture(300, "Truss", ())
    console.add_fixture(301, "On the truss", parent=truss)
    put(console, 301, posx=2, posz=-1)
    assert "on_stage" not in call(server.ma3_get_positions, "301")["positions"][0]
    put(console, 300, posy=3, posz=6, rotz=90)
    r = call(server.ma3_get_positions, "301")
    assert r["positions"][0] == {"name": "On the truss", "fixture": 301, "x": 2, "y": 0, "z": -1, "on_stage": {"x": 0, "y": 5, "z": 5}}
    assert r["relative_to"] == [{"name": "Truss", "fid": 300, "fixtures": "301", "x": 0, "y": 3, "z": 6, "rot_z": 90}]
    put(console, 300, posy=0, posz=0, rotz=0, rotx=90)
    assert call(server.ma3_get_positions, "301")["positions"][0]["on_stage"] == {"x": 2, "y": 1, "z": 0}
    put(console, 300, rotx=0, roty=90)
    assert call(server.ma3_get_positions, "301")["positions"][0]["on_stage"] == {"x": -1, "y": 0, "z": -2}


# ---- moving -----------------------------------------------------------------------------


def test_set(console, stage):
    r = call(server.ma3_set_positions, [{"fixtures": "1 Thru 2", "x": 1.5, "z": 6}, {"fixtures": "Group 2", "rot_x": -30}])
    assert at(console, 1, 2, 3) == [(1.5, 0, 6), (1.5, 0, 6), (0, 0, 0)]
    assert places(console)[104] == (0, 0, 0, -30, 0, 0)
    assert r["moved"] == 6
    assert r["fixtures_moved"][0] == {"fixture": 1, "was": {"x": 0, "z": 0}, "now": {"x": 1.5, "z": 6}}
    stage.commands.clear()  # these are outside of Preview, but do not touch the stage


def test_move_by_an_amount(console):
    put(console, 1, posx=2, rotz=170)
    call(server.ma3_set_positions, [{"fixtures": "1 Thru 2", "x": -0.5, "rot_z": 20}], relative=True)
    assert [places(console)[f] for f in (1, 2)] == [(1.5, 0, 0, 0, 0, -170), (-0.5, 0, 0, 0, 0, 20)]


def test_tiny_and_turned_numbers(console):
    """MA3 takes 1e-05 for 1, and 190 degrees are -170."""
    call(server.ma3_set_positions, [{"fixtures": "1", "x": 0.00001, "y": -0.0004, "z": 1.23456, "rot_x": 190, "rot_z": 360}])
    assert places(console)[1] == (0, 0, 1.235, -170, 0, 0)


@pytest.mark.parametrize("angles, usual", [((0, 120, 0), (180, 60, 180)), ((10, -200, 30), (-170, 20, -150)), ((0, 540, 0), (180, 0, 180))])
def test_the_same_rotation_in_other_angles(console, angles, usual):
    """MA3 keeps a quaternion, so rot_y is read as -90 to 90 and the others change with it."""
    r = call(server.ma3_set_positions, [{"fixtures": "1", **dict(zip(("rot_x", "rot_y", "rot_z"), angles))}])
    assert [abs(v) if abs(v) == 180 else v for v in places(console)[1][3:]] == pytest.approx(usual, abs=0.01)
    assert r["moved"] == 1
    assert call(server.ma3_set_positions, [{"fixtures": "1", **dict(zip(("rot_x", "rot_y", "rot_z"), angles))}])["moved"] == 0


def test_undo_with_rot_y_at_90(console):
    """The other two angles are the same turn there, and MA3 mixes them up."""
    call(server.ma3_set_positions, [{"fixtures": "1", "rot_x": 20, "rot_y": 90, "rot_z": 50}])
    was = beam(places(console)[1])
    change = call(server.ma3_set_positions, [{"fixtures": "1", "rot_x": 40, "rot_y": 10, "rot_z": -70}])["change_id"]
    assert places(console)[1][3:] == pytest.approx((40, 10, -70), abs=0.01)
    undo = call(server.ma3_undo_change, change)["change_id"]
    assert beam(places(console)[1]) == pytest.approx(was, abs=0.001)
    call(server.ma3_undo_change, undo)
    assert places(console)[1][3:] == pytest.approx((40, 10, -70), abs=0.01)


def test_only_what_was_moved_goes_back(console):
    change = call(server.ma3_set_positions, [{"fixtures": "1", "x": 3}])["change_id"]
    put(console, 1, posz=7, rotx=20)
    call(server.ma3_undo_change, change)
    assert places(console)[1] == (0, 0, 7, 20, 0, 0)


def test_nothing_to_do(console):
    r = call(server.ma3_set_positions, [{"fixtures": "1", "x": 0}])
    assert (r["moved"], r["unchanged"], "change_id" in r) == (0, 1, False)
    assert call(server.ma3_get_change_log)["changes"] == []


@pytest.mark.parametrize("tool, args", [
    (server.ma3_set_positions, ([{"fixtures": "1 Thru 4", "x": 3}],)),
    (server.ma3_arrange_fixtures, ("1 Thru 4", "circle", None, None, [0, 0, 5], None, None, 2)),
])
def test_dry_run(console, tool, args):
    before = places(console)
    console.commands.clear()
    r = call(tool, *args, dry_run=True)
    assert r["dry_run"] and r["moved"] == 4 and r["fixtures_moved"]
    assert places(console) == before and console.commands == []
    assert call(server.ma3_get_change_log)["changes"] == []


def test_undo_and_redo(console):
    put(console, 1, posx=-2.8, rotx=-26)
    before = places(console)
    change = call(server.ma3_arrange_fixtures, "1 Thru 5", "line", start=[-4, 2, 6], end=[4, 2, 6], rot_x=10)["change_id"]
    after = places(console)
    assert call(server.ma3_undo_change, change, dry_run=True)["dry_run"] and places(console) == after
    undo = call(server.ma3_undo_change, change)["change_id"]
    assert places(console) == before
    assert error(server.ma3_undo_change, change).code == "already_undone"
    call(server.ma3_undo_change, undo)
    assert places(console) == after


def test_undo_after_somebody_moved_it(console):
    change = call(server.ma3_set_positions, [{"fixtures": "1 Thru 2", "x": 3}])["change_id"]
    put(console, 1, posx=4)
    e = error(server.ma3_undo_change, change)
    assert e.code == "changed" and "Fixture 1" in str(e)
    assert at(console, 1, 2) == [(4, 0, 0), (3, 0, 0)]
    call(server.ma3_undo_change, change, override=True)
    assert at(console, 1, 2) == [(0, 0, 0), (0, 0, 0)]


def test_undo_takes_back_millimeters(console):
    put(console, 1, posy=2.8)
    change = call(server.ma3_set_positions, [{"fixtures": "1", "y": 2.805}])["change_id"]
    assert at(console, 1) == [(0, 2.805, 0)]
    call(server.ma3_undo_change, change)
    assert at(console, 1) == [(0, 2.8, 0)]


def test_locked(console):
    """The whole patch can be locked. Each fixture says so then."""
    console.fixture(2)._locked = True
    e = error(server.ma3_set_positions, [{"fixtures": "1 Thru 3", "x": 3}])
    assert (e.code, e.ran) == ("object_locked", "no")
    assert at(console, 1) == [(0, 0, 0)]


def test_read_mode(console):
    console.global_vars.data["MCP_MODE"] = "read"
    assert error(server.ma3_set_positions, [{"fixtures": "1", "x": 3}]).code == "locked"
    assert call(server.ma3_get_positions, "1")["count"] == 1


@pytest.mark.parametrize("item, says", [
    ({"fixtures": "1"}, "no value"),
    ({"fixtures": "", "x": 1}, "which fixtures"),
    ({"fixtures": "1", "x": 1001}, "meters"),
    ({"fixtures": "201.1", "x": 1}, "cell"),
    ({"fixtures": "201.1 Thru 3", "x": 1}, "cell"),
    ({"fixtures": "77", "x": 1}, "77"),
    ({"fixtures": "1; Delete Fixture 1", "x": 1}, "not a fixture selection"),
])
def test_bad_arguments(console, item, says):
    before = places(console)
    assert says in str(error(server.ma3_set_positions, [{"fixtures": "2", "y": 1}, item]))
    assert places(console) == before


def test_twice_the_same_fixture(console):
    assert "more than one" in str(error(server.ma3_set_positions, [{"fixtures": "1 Thru 3", "x": 1}, {"fixtures": "Group 1", "x": 2}]))


def test_not_twice_as_far(console):
    """What is in a grouping fixture moves along with it."""
    truss = console.add_fixture(300, "Truss", ())
    console.add_fixture(301, "On the truss", parent=truss)
    items = [{"fixtures": "300 Thru 301", "x": 1}]
    assert "moves along" in str(error(server.ma3_set_positions, items, relative=True))
    r = call(server.ma3_set_positions, [{"fixtures": "300", "x": 1}], relative=True)
    assert r["fixtures_or_cells_in_them"] == 1


# ---- when the real fixture turns -----------------------------------------------------------


@pytest.fixture
def aimed(console):
    """Fixture 11 is aimed at a point in the room, and 12 could be."""
    for fid in (11, 12):
        console.add_fixture(fid, None, (*SPOT, *XYZ))
    console.operator.cmd("Fixture 11")
    console.operator.cmd('Attribute "XYZ_X" At 60')
    return console


@pytest.mark.usefixtures("careful")
def test_aimed_by_xyz(aimed):
    e = error(server.ma3_set_positions, [{"fixtures": "11 Thru 12", "x": 1}])
    assert (e.code, e.ran) == ("would_change_stage", "no") and "Fixture 11 is aimed" in str(e)
    assert "Fixture 11" in call(server.ma3_set_positions, [{"fixtures": "11", "x": 1}], dry_run=True)["would_stop"]
    call(server.ma3_set_positions, [{"fixtures": "12", "x": 1}])
    change = call(server.ma3_set_positions, [{"fixtures": "11", "x": 1}], allow_live=True)["change_id"]
    assert at(aimed, 11, 12) == [(1, 0, 0), (1, 0, 0)]
    assert error(server.ma3_undo_change, change).code == "would_change_stage"
    assert "Fixture 11" in call(server.ma3_undo_change, change, dry_run=True)["would_stop"]
    undo = call(server.ma3_undo_change, change, allow_live=True)["change_id"]
    assert error(server.ma3_undo_change, undo).code == "would_change_stage"


@pytest.mark.usefixtures("careful")
def test_the_truss_with_an_aimed_fixture(aimed):
    truss = aimed.add_fixture(300, "Truss", ())
    inside = aimed.add_fixture(301, None, (*SPOT, *XYZ), parent=truss)
    aimed.operator.cmd(f"Fixture {inside.fid}")
    aimed.operator.cmd('Attribute "XYZ_Z" At 60')
    assert "Fixture 301 is aimed" in str(error(server.ma3_set_positions, [{"fixtures": "300", "z": 1}]))


# ---- shapes -----------------------------------------------------------------------------


def arrange(console, fixtures, shape, **args):
    call(server.ma3_arrange_fixtures, fixtures, shape, **args)


def test_line(console):
    arrange(console, "1 Thru 5", "line", start=[-4, 2, 6], end=[4, 4, 5])
    assert at(console, 1, 2, 3, 4, 5) == [(-4, 2, 6), (-2, 2.5, 5.75), (0, 3, 5.5), (2, 3.5, 5.25), (4, 4, 5)]
    arrange(console, "5 Thru 1", "line", start=[-4, 0, 0], end=[4, 0, 0])
    assert at(console, 1, 5) == [(4, 0, 0), (-4, 0, 0)]
    arrange(console, "1", "line", start=[-4, 0, 0], end=[2, 0, 0])
    assert at(console, 1) == [(-1, 0, 0)]


def test_grid(console):
    arrange(console, "1 Thru 6", "grid", center=[1, 2, 6], columns=3, spacing=[2, 1])
    assert at(console, 1, 2, 3, 4, 5, 6) == [(-1, 1.5, 6), (1, 1.5, 6), (3, 1.5, 6), (-1, 2.5, 6), (1, 2.5, 6), (3, 2.5, 6)]
    arrange(console, "1 Thru 5", "grid", center=[0, 3, 2], columns=2, spacing=[1, 1], upright=True)
    assert at(console, 1, 2, 3, 4, 5) == [(-0.5, 3, 3), (0.5, 3, 3), (-0.5, 3, 2), (0.5, 3, 2), (-0.5, 3, 1)]


def test_circle(console):
    arrange(console, "1 Thru 4", "circle", center=[0, 1, 5], radius=2, turn_to_center=True, rot_x=45)
    assert at(console, 1, 2, 3, 4) == [(2, 1, 5), (0, 3, 5), (-2, 1, 5), (0, -1, 5)]
    now = places(console)
    assert [now[f][3:] for f in (1, 2, 3, 4)] == [(45, 0, 90), (45, 0, 180), (45, 0, -90), (45, 0, 0)]


def beam(place):
    """Where the beam goes: straight down, turned around x, then y, then z."""
    x, y, z = map(math.radians, place[3:])
    a, b, c = 0, math.sin(x), -math.cos(x)
    a, c = c * math.sin(y) + a * math.cos(y), c * math.cos(y) - a * math.sin(y)
    return a * math.cos(z) - b * math.sin(z), a * math.sin(z) + b * math.cos(z), c


@pytest.mark.parametrize("upright", [False, True])
def test_the_beams_meet_in_the_center(console, upright):
    more = {} if upright else {"rot_x": 90}
    arrange(console, "1 Thru 7", "circle", center=[1, 2, 5], radius=2, from_angle=10, to_angle=250, upright=upright, turn_to_center=True, **more)
    for fid in range(1, 8):
        place = places(console)[fid]
        end = [p + 2 * d for p, d in zip(place, beam(place))]
        assert end == pytest.approx([1, 2, 5], abs=0.005)


def test_arc(console):
    arrange(console, "1 Thru 3", "circle", center=[0, 0, 0], radius=1, from_angle=180, to_angle=0)
    assert at(console, 1, 2, 3) == [(-1, 0, 0), (0, 1, 0), (1, 0, 0)]


@pytest.mark.parametrize("shape, args, says", [
    ("line", {"start": [0, 0, 0]}, "end"),
    ("line", {"start": [0, 0], "end": [1, 1, 1]}, "start"),
    ("line", {"start": [0, 0, 0], "end": [1, 1, 1], "radius": 2}, "radius has no meaning"),
    ("grid", {"center": [0, 0, 0], "columns": 0, "spacing": [1, 1]}, "columns"),
    ("grid", {"center": [0, 0, 0], "columns": 2}, "spacing"),
    ("circle", {"center": [0, 0, 0], "radius": 0}, "radius"),
    ("circle", {"center": [0, 0, 0], "radius": 1, "to_angle": 400}, "360"),
    ("circle", {"center": [0, 0, 0], "radius": 1, "turn_to_center": True, "rot_z": 5}, "rot_z"),
])
def test_bad_shapes(console, shape, args, says):
    before = places(console)
    e = error(server.ma3_arrange_fixtures, "1 Thru 4", shape, **args)
    assert e.code == "bad_argument" and says in str(e)
    assert places(console) == before


def test_hundreds_of_fixtures(console):
    """All in one step for Oops, and the console gets its frames in between."""
    for fid in range(1001, 1401):
        console.add_fixture(fid, None, ("Dimmer",))
    frames, first = console.frames, len(console.oops)
    r = call(server.ma3_arrange_fixtures, "1001 Thru 1400", "grid", center=[0, 0, 6], columns=20, spacing=[1, 1], rot_x=10)
    assert r["moved"] == 400 and len(r["fixtures_moved"]) == 100 and r["not_listed"] == 300
    assert len({group for group, _ in console.oops[first:]}) == 1
    assert console.frames - frames > 5


@pytest.mark.parametrize("by_us", [True, False])
def test_the_patch_is_open(console, by_us):
    """At the station of the agent the move would be lost when it is closed, and at another one it is refused."""
    change = call(server.ma3_set_positions, [{"fixtures": "1", "x": 1}])["change_id"]
    before = places(console)
    open_patch(console, by_us)
    e = error(server.ma3_set_positions, [{"fixtures": "1", "x": 7.5}])
    assert (e.code, e.ran) == ("busy", "no") and "patch menu" in str(e)
    assert error(server.ma3_undo_change, change).code == "busy"
    assert "patch menu" in call(server.ma3_set_positions, [{"fixtures": "1", "x": 7.5}], dry_run=True)["would_stop"]
    console.rig.go(console.rig.owner, "Root")
    assert places(console) == before
    call(server.ma3_undo_change, change)


def test_an_undo_that_does_nothing_does_not_count(console):
    change = call(server.ma3_set_positions, [{"fixtures": "9", "x": 1}])["change_id"]
    fixture = console.fixture(9)
    console.fixtures[fixture.index].fid = 999
    e = error(server.ma3_undo_change, change, override=True)
    assert e.code == "cannot_undo" and "Fixture 9 does not exist" in str(e)
    fixture.fid = 9
    call(server.ma3_undo_change, change)
