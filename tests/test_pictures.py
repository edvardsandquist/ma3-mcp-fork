"""Pictures and films of the 3D view."""

import json
import re
from pathlib import Path

import anyio
import pytest
from conftest import error
from fake_ma3 import png

from ma3_mcp import config, pictures, server


@pytest.fixture(autouse=True)
def videos(tmp_path_factory, monkeypatch):
    """Films do not go into the real folder."""
    folder = tmp_path_factory.mktemp("videos")
    monkeypatch.setenv("MA3_VIDEO_DIR", str(folder))
    return folder


@pytest.fixture
def screen(console, folder):
    """Whatever happens: the stage stays as it is, the old view comes back, and nothing is left behind."""
    before = console.stage(), dict(console.screens[1].view), len(console.agent.profile.Cameras._kids)
    console.stage_changes.clear()
    yield console
    console.wait(lambda: not list(folder.glob("mcp_frame_*")))
    assert console.stage_changes == [] and (console.stage(), console.screens[1].view, len(console.agent.profile.Cameras._kids)) == before
    assert console.agent.profile.Views._kids == console.images._kids == []
    assert console.flash._props["rgba"] == "00FFFF40"
    assert console.agent.env.name == "Normal" and console.previewed_cue is None
    assert not (folder / "mcp_view.xml").exists()


def look(**arguments):
    text, image = server.ma3_look(**arguments)
    return json.loads(text), image.data


def test_a_cue_is_shown_in_preview(screen):
    r, image = look(cue=4.5)
    assert (r["sequence"], r["cues"][0]["cue"], r["cues"][0]["name"], r["camera"]) == (1, 4.5, "Bridge", "front")
    assert [s.cue for s in screen.shots] == [(1, 4500)] and image == png((0, 0, 45))
    # Without the flash, which would tint the next picture
    assert screen.shots[0].flash == "00000000" and screen.shots[0].width == 1280


def test_the_stage_as_it_is(screen):
    r, image = look()
    assert r["cues"] == [] and [s.cue for s in screen.shots] == [None] and image == png((200, 0, 0))
    assert screen.sent("^Preview") == []


def test_the_camera_has_all_fixtures_in_the_picture(screen):
    for no, fixture in enumerate(screen.fixtures):
        fixture._props.update(posx=no * 2 - 20, posy=no % 3, posz=6)
    look(camera="Front Left")
    look(camera="top")
    look(camera="foh")
    look(camera="2")
    left, top, own, second = screen.shots
    assert left.position["posx"] < -5 and left.position["posy"] < -5 and left.position["pan"] == 45
    assert top.position["posz"] > 10 and top.position["tilt"] == 90
    assert (own.camera, second.camera) == ("FOH", "Front")


def test_without_positions_the_answer_says_so(screen):
    assert "No fixture has a position" in " ".join(look()[0]["warnings"])


def test_a_film_plays_the_cues_one_after_the_other(screen, videos):
    screen.seconds_per_look = 0.02
    text, image = server.ma3_record(cues=[1, 2], seconds=2)
    r = json.loads(text)
    cues = [s.cue[1] for s in screen.shots]
    assert cues == sorted(cues) and set(cues) == {1000, 2000} and r["pictures"] == len(cues) > 10
    assert [c["at"] for c in r["cues"]] == [0, pytest.approx(2, abs=0.2)]
    video = Path(r["video"])
    assert video.parent == videos and video.read_bytes()[4:8] == b"ftyp" and r["seconds"] == 4
    assert image.data.startswith(b"\x89PNG") and r["overview"].count(",") == 9


def test_a_film_of_the_stage(screen):
    screen.seconds_per_look = 0.02
    r = json.loads(server.ma3_record(seconds=1)[0])
    assert {s.cue for s in screen.shots} == {None} and "Stage" in r["video"]


@pytest.mark.parametrize("tool, arguments, code, text", [
    (server.ma3_look, {"cue": 77}, "not_found", "has no cue 77"),
    (server.ma3_look, {"screen": 2}, "no_screen", "no open screen 2"),
    (server.ma3_look, {"camera": "Balcony"}, "bad_argument", 'no camera "Balcony"'),
    (server.ma3_record, {"cues": [1, 2], "seconds": 31}, "bad_argument", "up to 60 seconds"),
])
def test_what_is_not_possible(screen, tool, arguments, code, text):
    e = error(tool, **arguments)
    assert e.code == code and text in str(e) and screen.shots == []


def test_an_empty_picture_is_an_error(screen):
    """MA3 answers OK to a picture of a screen that nobody sees."""
    screen.after("^View 9", lambda: screen.before("^Store Image", lambda: screen.screens[1].view.update({"3d": False})))
    e = error(server.ma3_look)
    assert e.code == "no_picture"


def test_the_operator_stops_a_film(screen):
    screen.seconds_per_look = 0.001
    screen.after("^Preview Sequence", lambda: screen.global_vars.data.update(MCP_MODE="off"))
    assert error(server.ma3_record, cues=[1], seconds=10).code == "locked"


def test_no_picture_of_the_stage_while_somebody_uses_preview(console):
    console.agent.cmd("Preview On")
    assert error(server.ma3_look).code == error(server.ma3_look, cue=1).code == "in_preview"
    assert console.shots == [] and console.sent("^(Store|View)") == []


def test_reading_alone_is_not_enough(console):
    console.global_vars.data["MCP_MODE"] = "read"
    assert error(server.ma3_look).code == "locked"


def test_the_plugin_was_ended_while_the_3d_view_was_open(console, impatient):
    console.after("^Store Image", console.kill)
    error(server.ma3_look, cue=1)
    console.wait(lambda: not console.calls)
    assert console.screens[1].view["3d"]
    console.previewed_cue = None  # loading a show or the plugins does that
    console.call()
    server.ma3_status()
    server.ma3_recover()
    look()
    assert console.screens[1].view["name"] == "Programming" and console.agent.profile.Views._kids == console.images._kids == []


def test_pictures_reach_the_client(screen):
    async def go():
        return await server.mcp.call_tool("ma3_look", {"cue": 2})

    result = anyio.run(go)
    blocks = result[0] if isinstance(result, tuple) else result
    assert [b.type for b in blocks] == ["text", "image"] and blocks[1].mimeType == "image/png"


def test_pictures_of_a_crashed_server_are_deleted(folder, monkeypatch):
    old, new = folder / "mcp_frame_a_0001.xml", folder / "mcp_frame_b_0001.xml"
    old.touch(), new.touch()
    monkeypatch.setattr(pictures, "OLD_SECONDS", -1)
    pictures.remove(None)
    assert not old.exists() and not new.exists()


def test_the_folder_for_films(monkeypatch):
    monkeypatch.delenv("MA3_VIDEO_DIR")
    assert re.search(r"(Movies|Videos)/MA3 MCP$", config.get_video_dir().as_posix())
