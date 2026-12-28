"""Requests and answers: nothing may look like success when it was none, and nothing may run twice."""

import inspect
import json
import os
import sys
import threading
import time
import zlib

import pytest
from areas import collect
from conftest import call, error

from ma3_mcp import ma3_comm, server
from ma3_mcp.errors import MA3Error

# Arguments that every tool accepts.
SAMPLES = {
    "ma3_check_command": ["x-1"],
    "ma3_apply_preset_to_cue": ["4.1", "1 Thru 5", 10],
    "ma3_set_cue_values": ["1", {"Dimmer": 50}, 10],
    "ma3_program_cues": [[{"cue": 10, "looks": [{"fixtures": "1", "presets": ["4.1"]}]}]],
    "ma3_command": ["ClearAll"],
    "ma3_list_attributes": [1],
    "ma3_get_attribute": [1, "Dimmer"],
    "ma3_get_fixture_value": [1, "Dimmer"],
    "ma3_set_attribute_single": [1, "Dimmer", 50],
    "ma3_get_preset_usage": ["4.1"],
    "ma3_select": ["1 Thru 5"],
    "ma3_set_attribute": ["Dimmer", 50],
    "ma3_set_color": [100, 0, 0],
    "ma3_set_position": [50, 50],
    "ma3_store_cue": [10],
    "ma3_store_cue_part": [10, 1],
    "ma3_set_cue_timing": [1],
    "ma3_set_cue_trigger": [1, "Go"],
    "ma3_delete_cue": [1],
    "ma3_undo_change": ["x"],
    "ma3_goto_cue": [1],
    "ma3_playback": ["go"],
    "ma3_assign_to_executor": ["Sequence", 1, 1, 201],
    "ma3_label_executor": [1, 201, "Name"],
    "ma3_executor_fader": [1, 201, 50],
    "ma3_executor_go": [1, 201],
    "ma3_query": ["Sequence 1"],
    "ma3_get_property": ["Sequence 1", "Name"],
    "ma3_get_all_properties": ["Sequence 1"],
    "ma3_list_children": ["Sequence 1"],
    "ma3_get_cue_values": [1],
    "ma3_get_cue_contents": [1],
    "ma3_get_fixture_status": [1],
} | collect("ARGUMENTS")
TOOLS = sorted(name for name in dir(server) if name.startswith("ma3_") and inspect.isfunction(getattr(server, name)))


def message(request_id, body, state=None):
    """A request (without state) or an answer in the format of the files."""
    data = json.dumps(body).encode()
    head = f"MCP2 {request_id} {state}" if state else f"{request_id}:listattr:MCP2"
    return f"{head} {len(data)} {zlib.crc32(data):08x}\n".encode() + data


def answer_to(request_id, console, folder):
    """Waits for the whole answer to a request that the test wrote into the file by itself."""
    found = []

    def arrived():
        found[:] = ma3_comm._parse((folder / "mcp_response.txt").read_bytes(), request_id) or ("",)
        return found[0] == "done"

    console.wait(arrived)
    return found[1]


# ---- no answer ----------------------------------------------------------------


@pytest.mark.parametrize("name", TOOLS)
def test_every_tool_reports_when_the_console_stops_answering(console, agent, impatient, name):
    call(server.ma3_status)
    console.freeze()
    args = SAMPLES.get(name, [])
    if name == "ma3_status":
        r = call(server.ma3_status)
        assert r["connected"] is False
        assert "did not answer" in r["problem"]
        return
    e = error(getattr(server, name), *args)
    assert (e.code, e.ran) == ("no_answer", "unknown")
    assert "may still run" in str(e)
    assert e.request_id in str(e)


def test_a_command_is_not_sent_when_the_console_never_answered(console, impatient, folder):
    console.freeze()
    e = error(server.ma3_delete_cue, 1, override=True)
    assert (e.code, e.ran, e.retry_safe) == ("no_answer", "no", True)
    assert "was not sent" in str(e)
    # Nothing is left behind that could run later.
    assert (folder / "mcp_command.txt").read_bytes() == b""
    console.run()
    call(server.ma3_status)
    assert console.sequence(1).cue(1)


def test_a_command_that_nobody_took_is_withdrawn(console, impatient, folder):
    call(server.ma3_status)
    console.freeze()
    e = error(server.ma3_delete_cue, 1, override=True)
    assert e.ran == "unknown"
    assert (folder / "mcp_command.txt").read_bytes() == b""
    console.run()
    r = call(server.ma3_check_command, e.request_id)
    assert r["found"] is False
    assert "has not run" in r["note"]
    assert console.sequence(1).cue(1)


def test_a_late_result_can_be_looked_up(console, agent, impatient):
    call(server.ma3_status)
    hang = threading.Event()
    console.after(r"^Store Sequence 5 Cue 7", lambda: hang.wait(5))
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 7, sequence=5)
    assert (e.code, e.ran) == ("no_answer", "unknown")
    assert "took the command" in str(e)
    hang.set()
    console.wait(lambda: console.agent.env.name == "Normal")
    r = call(server.ma3_check_command, e.request_id)
    assert r["succeeded"] is True
    assert r["result"]["cues"][0]["cue"] == 7
    assert console.cue_links(5, 7) == {"4.1"}


def test_a_late_error_can_be_looked_up(console, agent, impatient):
    call(server.ma3_status)
    hang = threading.Event()
    console.answer(r"^Store Sequence 5", "Cannot Create Object")
    console.after(r"^At Preset", lambda: hang.wait(5))
    e = error(server.ma3_apply_preset_to_cue, "4.1", "1", 7, sequence=5)
    hang.set()
    console.wait(lambda: console.agent.env.name == "Normal")
    r = call(server.ma3_check_command, e.request_id)
    assert r["succeeded"] is False
    assert "Cannot Create Object" in r["message"]


def test_a_dry_run_can_be_looked_up_too(console, agent):
    call(server.ma3_set_cue_values, "1", {"Dimmer": 5}, 7, dry_run=True)
    r = call(server.ma3_check_command, f"{agent.id}-{agent._count}")
    assert (r["succeeded"], r["dry_run"], r["ran"]) == (True, True, "no") and "nothing was changed" in r["note"]


@pytest.mark.parametrize("times, what", [
    (60, lambda: call(server.ma3_status)), (205, lambda: call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 8, dry_run=True)),
], ids=["reading", "dry runs"])
def test_what_changes_nothing_does_not_push_a_change_out_of_the_records(console, agent, times, what):
    call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)
    request_id = f"{agent.id}-{agent._count}"
    for _ in range(times):
        what()
    r = call(server.ma3_check_command, request_id)
    assert (r["found"], r["succeeded"], r["ran"]) == (True, True, "yes")


def test_a_change_that_is_too_old_is_not_called_harmless(console, agent):
    """Without a record it could be taken for a command that never ran."""
    call(server.ma3_select, "1")
    request_id = f"{agent.id}-{agent._count}"
    for _ in range(205):
        call(server.ma3_select, "2")
    r = call(server.ma3_check_command, request_id)
    assert r["found"] is False and "so long ago" in r["note"] and "has not run" not in r["note"]
    # One that was never sent is told apart from that.
    assert "has not run" in call(server.ma3_check_command, f"{agent.id}-99999")["note"]


def test_a_command_that_was_cut_off_by_a_crash(console, agent, impatient):
    call(server.ma3_status)
    console.after("^Store Sequence 1 Cue 7", console.kill)
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)
    assert e.ran == "unknown"
    console.call()
    console.wait(lambda: console.calls)
    r = call(server.ma3_check_command, e.request_id)
    assert (r["found"], r["state"]) == (True, "interrupted") and "it can be half done" in r["note"]


def test_a_long_job_is_not_a_timeout(console, monkeypatch):
    """The plugin shows that it is alive while it works."""
    call(server.ma3_status)
    monkeypatch.setattr(ma3_comm, "get_timeout", lambda: 0.3)
    began = time.time()
    console.lua.globals().os.time = lambda *_: int((time.time() - began) * 20)  # a "second" is 50 ms
    console.on_frame.append(lambda: time.sleep(0.15))
    started = time.monotonic()
    r = call(server.ma3_apply_preset_to_cue, "4.1", "1 Thru 10", 7, sequence=5)
    assert r["cues"][0]["values"] == 30
    assert time.monotonic() - started > 0.5, "this has to take longer than the timeout"


# ---- old commands ---------------------------------------------------------------


@pytest.mark.parametrize("left_over", [
    b"17-1:cmd:Go+ Sequence 1",
    message("17-1", {"v": 2, "id": "17-1", "op": "hello", "args": {}}),
    message("17-1", {"v": 2, "id": "17-1", "inst": "old", "op": "cmd", "args": {"command": "ClearAll"}}),
])
def test_what_was_written_before_the_start_never_runs(idle_console, agent, folder, left_over):
    (folder / "mcp_command.txt").write_bytes(left_over)
    (folder / "mcp_response.txt").write_bytes(b"an old answer")
    idle_console.call()
    for _ in range(50):
        idle_console.step()
    assert idle_console.commands == []
    assert (folder / "mcp_command.txt").read_bytes() == b""
    assert (folder / "mcp_response.txt").read_bytes() == b""
    idle_console.run()
    assert call(server.ma3_status)["ignored_at_start"] == "17-1"


def test_it_does_not_run_either_when_the_file_cannot_be_emptied(idle_console, agent, folder):
    left_over = message("17-1", {"v": 2, "id": "17-1", "op": "hello", "args": {}})
    (folder / "mcp_command.txt").write_bytes(left_over)
    idle_console.lua.execute("""
        local open = io.open
        write_protected = true
        io.open = function(path, mode)
            if write_protected and mode == "wb" and path:find("mcp_command") then return nil, "in use" end
            return open(path, mode)
        end""")
    idle_console.call()
    for _ in range(100):
        idle_console.step()
    assert (folder / "mcp_response.txt").read_bytes() == b""
    idle_console.lua.globals().write_protected = False
    idle_console.run()
    assert call(server.ma3_status)["connected"] is True


def test_a_request_runs_once_although_the_file_cannot_be_emptied(console, agent, folder):
    call(server.ma3_status)
    console.lua.execute("""
        local open = io.open
        write_protected = true
        io.open = function(path, mode)
            if write_protected and mode == "wb" and path:find("mcp_command") then return nil, "in use" end
            return open(path, mode)
        end""")
    call(server.ma3_select, "1 Thru 3")
    frames = console.frames
    console.wait(lambda: console.frames > frames + 100)
    assert console.sent("^Fixture") == ["Fixture 1 Thru 3"]
    console.lua.globals().write_protected = False


def test_a_request_that_shows_up_again_does_not_run_again(console, agent, folder):
    """A network share can bring an old version of a file back."""
    call(server.ma3_status)
    request = message("b-1", {"id": "b-1", "op": "cmd", "inst": agent.greeting["instance"], "args": {"command": "Fixture 1"}})
    for _ in range(2):
        (folder / "mcp_response.txt").write_bytes(b"")
        (folder / "mcp_command.txt").write_bytes(request)
        assert answer_to("b-1", console, folder)["result"]["answer"] == "OK"
    assert console.sent() == ["Fixture 1"]


@pytest.mark.parametrize("seconds, runs", [(3, True), (3600, False)])
def test_a_request_that_waited_while_the_console_stood_still(console, agent, folder, seconds, runs):
    """The client is long gone when the console goes on. The show can be anywhere by then."""
    call(server.ma3_status)
    console.freeze()
    request = {"v": 2, "id": "b-1", "op": "cue.delete", "inst": agent.greeting["instance"], "args": {"cue": 2000, "sequence": 1, "override": True}}
    (folder / "mcp_command.txt").write_bytes(message("b-1", request))
    console.ahead += seconds
    console.run()
    answer = answer_to("b-1", console, folder)
    if runs:
        assert answer["ok"] and console.sequence(1).cue(2) is None
    else:
        assert (answer["error"]["code"], answer["error"]["ran"]) == ("late", "no") and "Nothing was run" in answer["error"]["message"]
        assert console.sent() == [] and console.sequence(1).cue(2)
        assert "has not run" in call(server.ma3_check_command, "b-1")["note"]
    call(server.ma3_get_cue_values, 1)  # the next one runs


def test_an_old_request_is_not_answered_any_more(console, agent, folder):
    """The answer to it would hide the one that the client is waiting for."""
    call(server.ma3_status)
    old = f"{agent.id}-{agent._count}"
    call(server.ma3_get_cue_values, 1)
    newest = (folder / "mcp_response.txt").read_bytes()
    for request_id in (old, f"{agent.id}-0"):
        request = {"id": request_id, "op": "cmd", "inst": agent.greeting["instance"], "args": {"command": "ClearAll"}}
        (folder / "mcp_command.txt").write_bytes(message(request_id, request))
        frames = console.frames
        console.wait(lambda: console.frames > frames + 30)
    assert console.sent() == [] and (folder / "mcp_response.txt").read_bytes() == newest


def test_a_change_is_not_sent_to_a_restarted_plugin(console, agent):
    """After a restart another show may be loaded, so what was read before does not count."""
    call(server.ma3_get_cue_values, 1)
    assert agent.seen(1000)
    console.kill()
    console.wait(lambda: not console.calls)
    console.call()
    e = error(server.ma3_delete_cue, 1)
    assert (e.code, e.ran) == ("plugin_restarted", "no")
    assert "user MCP, station FOH-2, show file tour_2026" in str(e)
    assert not agent.seen(1000)
    assert error(server.ma3_delete_cue, 1).code == "not_read"
    assert console.sequence(1).cue(1)


def test_a_change_is_not_made_in_another_show(console, agent):
    """Nobody knows whether onPC ends the plugin when another show is loaded, so it looks itself."""
    call(server.ma3_get_cue_values, 1)
    console.socket._props["showfile"] = "other_show"
    e = error(server.ma3_delete_cue, 1)
    assert (e.code, e.ran) == ("plugin_restarted", "no")
    assert "another show was opened" in str(e) and "show file other_show" in str(e)
    assert error(server.ma3_delete_cue, 1).code == "not_read"
    assert call(server.ma3_status)["showfile"] == "other_show"
    assert console.sent() == [] and console.calls


def test_the_plugin_has_to_run_as_the_right_user(console, monkeypatch):
    """MA3_USER: somebody may have started it at the wrong station."""
    monkeypatch.setenv("MA3_USER", "Agent")
    e = error(server.ma3_select, "1")
    assert (e.code, e.ran) == ("wrong_user", "no")
    assert 'runs as user "MCP" on station FOH-2, but this server may only work as "Agent"' in str(e)
    assert 'runs as user "MCP"' in call(server.ma3_status)["problem"]
    assert console.commands == []
    monkeypatch.setenv("MA3_USER", "")
    assert "The setting MA3_USER is empty" in call(server.ma3_whoami)["note"]
    monkeypatch.setenv("MA3_USER", " mcp ")
    assert "note" not in call(server.ma3_whoami)
    assert call(server.ma3_select, "1")["count"] == 1


def test_reading_goes_on_after_a_restart(console):
    call(server.ma3_status)
    console.kill()
    console.wait(lambda: not console.calls)
    console.call()
    assert call(server.ma3_list_groups)["total_count"] == 4


# ---- damaged and foreign messages -----------------------------------------------


def test_incomplete_answers_are_not_accepted():
    complete = message("a-1", {"ok": True, "result": {"text": "all of it"}}, "done")
    assert ma3_comm._parse(complete, "a-1") == ("done", {"ok": True, "result": {"text": "all of it"}})
    for end in range(len(complete)):
        assert ma3_comm._parse(complete[:end], "a-1") is None
    assert ma3_comm._parse(complete.replace(b"all", b"not"), "a-1") is None
    assert ma3_comm._parse(complete, "a-2") is None
    assert ma3_comm._parse(None, "a-1") is None
    assert ma3_comm._parse(b"", "a-1") is None


def test_an_answer_that_arrives_in_pieces_is_waited_for(console, monkeypatch):
    call(server.ma3_status)
    read, pieces = ma3_comm._read_uncached, iter([1, 0.3, 0.6, 0.9])

    def slow(path):
        data = read(path)
        return data[: int(len(data) * next(pieces, 1))] if path.name == "mcp_response.txt" else data

    monkeypatch.setattr(ma3_comm, "_read_uncached", slow)
    assert len(call(server.ma3_list_fixtures)["fixtures"]) == 15


def test_a_damaged_request_is_not_run(console, agent, folder):
    call(server.ma3_status)
    good = message("b-1", {"id": "b-1", "op": "cmd", "inst": agent.greeting["instance"], "args": {"command": "Fixture 1"}})
    (folder / "mcp_command.txt").write_bytes(good.replace(b"Fixture 1", b"Fixture 9"))
    e = answer_to("b-1", console, folder)["error"]
    assert (e["code"], e["ran"]) == ("bad_request", "no") and "damaged" in e["message"]
    assert console.commands == []


def test_a_request_with_half_of_its_text_waits_for_the_rest(console, agent, folder):
    call(server.ma3_status)
    good = message("b-1", {"id": "b-1", "op": "group.list", "inst": agent.greeting["instance"], "args": {}})
    (folder / "mcp_command.txt").write_bytes(good[:40])
    frames = console.frames
    console.wait(lambda: console.frames > frames + 10)
    (folder / "mcp_command.txt").write_bytes(good)
    assert answer_to("b-1", console, folder)["ok"] is True


def test_an_old_server_gets_an_error_and_nothing_runs(console, folder):
    (folder / "mcp_command.txt").write_bytes(b"99-1:cmd:ClearAll")
    console.wait(lambda: (folder / "mcp_response.txt").read_bytes().startswith(b"99-1:ERR:"))
    assert b"same version" in (folder / "mcp_response.txt").read_bytes()
    assert console.commands == []


def test_an_old_plugin_is_recognized(folder, agent, impatient):
    def old_plugin():
        while not (text := (folder / "mcp_command.txt").read_bytes() if (folder / "mcp_command.txt").exists() else b""):
            time.sleep(0.001)
        (folder / "mcp_response.txt").write_bytes(text.split(b":")[0] + b":ERR:Fixture not found")

    thread = threading.Thread(target=old_plugin)
    thread.start()
    e = error(server.ma3_list_groups)
    thread.join()
    assert e.code == "old_plugin"
    assert "mcp_server.lua" in str(e)


def test_an_old_plugin_next_to_the_new_one(console, folder, monkeypatch):
    """After an update the loop of version 2 can go on. Here it always answers before the new one does."""
    write, read, answers = ma3_comm._write, ma3_comm._try_read, []

    def write_request(path, data):
        console.lock.acquire()  # the new plugin does nothing until the client has seen the old answer
        write(path, data)
        answers.append(data.split(b":")[0] + b":ERR:Fixture not found")
        (folder / "mcp_response.txt").write_bytes(answers[-1])

    def read_answer(path):
        data = read(path)
        if answers and data == answers[-1]:
            answers.append(b"was seen")
            console.lock.release()
        return data

    monkeypatch.setattr(ma3_comm, "_write", write_request)
    monkeypatch.setattr(ma3_comm, "_try_read", read_answer)
    r = call(server.ma3_select, "1 Thru 3")
    assert r["count"] == 3 and len(answers) == 4
    assert "older version" in r["warnings"][0]
    assert console.sent("^Fixture") == ["Fixture 1 Thru 3"]


def test_an_unknown_operation_is_refused(console, agent):
    with pytest.raises(MA3Error) as caught:
        agent.request("does.not.exist")
    assert (caught.value.code, caught.value.ran) == ("unknown_op", "no")


# ---- the folder -----------------------------------------------------------------


def test_a_missing_network_folder_is_not_created(folder, agent, monkeypatch):
    monkeypatch.setenv("MA3_IPC_DIR", str(folder / "not mounted"))
    e = error(server.ma3_list_groups)
    assert (e.code, e.ran) == ("no_folder", "no")
    assert not (folder / "not mounted").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="F_NOCACHE only exists on macOS")
def test_reads_go_past_the_mac_file_cache(folder, monkeypatch):
    calls = []
    fcntl = ma3_comm.fcntl.fcntl
    monkeypatch.setattr(ma3_comm.fcntl, "fcntl", lambda fd, *args: calls.append(args) or fcntl(fd, *args))
    (folder / "file").write_bytes(b"x" * 200_000)
    assert ma3_comm._read_uncached(folder / "file") == b"x" * 200_000
    assert calls == [(48, 1)]


class Share:
    """A network share where writing the command file goes wrong."""

    def __init__(self, monkeypatch):
        self.open, self.write = os.open, os.write
        self.locked = self.broken = False
        self.files = set()
        monkeypatch.setattr(ma3_comm.os, "open", self._open)
        monkeypatch.setattr(ma3_comm.os, "write", self._write)

    def _open(self, path, flags, *args):
        command = str(path).endswith("mcp_command.txt") and flags & os.O_WRONLY
        if command and self.locked:
            raise PermissionError(13, "Permission denied")
        fd = self.open(path, flags, *args)
        (self.files.add if command else self.files.discard)(fd)
        return fd

    def _write(self, fd, data):
        n = self.write(fd, data)
        if self.broken and fd in self.files:
            self.locked = True
            raise OSError(5, "Input/output error")
        return n


@pytest.fixture
def share(monkeypatch):
    monkeypatch.setattr(ma3_comm.time, "sleep", lambda seconds, sleep=time.sleep: sleep(min(seconds, 0.001)))
    return Share(monkeypatch)


def test_a_command_file_that_cannot_be_written(console, share):
    call(server.ma3_status)
    share.locked = True
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)
    assert (e.code, e.ran, e.retry_safe) == ("no_folder", "no", True) and "Your command was not sent" in str(e)
    share.locked = False
    call(server.ma3_status)
    assert console.sequence(1).cue(7) is None


def test_an_error_while_writing_can_come_after_the_command_arrived(console, share):
    """The share reports an error, but the console has the whole command. Its answer counts."""
    call(server.ma3_status)
    share.broken = True
    r = call(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)
    assert r["cues"][0]["values"] == 1 and len(console.sent("^Store Sequence 1 Cue 7")) == 1


def test_a_command_that_cannot_be_taken_back(console, share, impatient):
    """The console does not answer, and the command is still there: it will run later."""
    call(server.ma3_status)
    console.freeze()
    share.broken = True
    e = error(server.ma3_set_cue_values, "1", {"Dimmer": 10}, 7)
    assert (e.code, e.ran) == ("no_answer", "unknown") and "The command may still run" in str(e)
    share.broken = share.locked = False
    console.run()
    console.wait(lambda: console.cue_values(1, 7))
    r = call(server.ma3_check_command, e.request_id)
    assert r["found"] is True


# ---- several clients ------------------------------------------------------------


def test_clients_do_not_get_in_each_others_way(console):
    clients = [ma3_comm.Connection(f"client {i}") for i in range(4)]
    failures = []

    def work(client, fixture):
        try:
            for _ in range(15):
                r = client.request("fix.attrs", {"fixture": fixture}).result
                assert r["fixture_id"] == fixture
        except Exception as e:  # noqa: BLE001
            failures.append(e)

    threads = [threading.Thread(target=work, args=(c, i + 1)) for i, c in enumerate(clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []


def test_a_busy_client_is_waited_for_and_then_reported(console, folder, agent, monkeypatch):
    monkeypatch.setattr(ma3_comm, "LOCK_WAIT_SECONDS", 0.2)
    with ma3_comm.ClientLock(folder / "mcp_client.lock"):
        e = error(server.ma3_select, "1")
    assert (e.code, e.ran, e.retry_safe) == ("busy", "no", True)
    assert console.commands == []
    assert call(server.ma3_select, "1")["count"] == 1


def test_the_lock_of_a_client_that_died_is_taken_over(console, folder, agent, monkeypatch):
    monkeypatch.setattr(ma3_comm, "LOCK_STALE_SECONDS", 0.1)
    (folder / "mcp_client.lock").write_bytes(b"somebody:3")
    assert call(server.ma3_status)["connected"] is True
    assert not (folder / "mcp_client.lock").exists()


def test_a_living_lock_is_not_taken_over(folder, monkeypatch):
    monkeypatch.setattr(ma3_comm, "LOCK_STALE_SECONDS", 0.15)
    monkeypatch.setattr(ma3_comm, "LOCK_WAIT_SECONDS", 0.6)
    monkeypatch.setattr(ma3_comm, "LOCK_REFRESH_SECONDS", 0.03)
    path, done = folder / "mcp_client.lock", threading.Event()

    def owner():
        with ma3_comm.ClientLock(path) as lock:
            while not done.is_set():
                lock.keep()
                time.sleep(0.01)

    thread = threading.Thread(target=owner)
    thread.start()
    time.sleep(0.05)
    with pytest.raises(MA3Error, match="Another MCP client"):
        ma3_comm.ClientLock(path).__enter__()
    done.set()
    thread.join()


def test_only_one_client_uses_the_live_programmer(console, agent, monkeypatch):
    other = ma3_comm.Connection("other agent")
    call(server.ma3_select, "1 Thru 3")
    with pytest.raises(MA3Error) as caught:
        other.request("sel.set", {"fixtures": "5"}, changes=True)
    assert caught.value.code == "busy"
    assert "test agent" in str(caught.value)
    # Reading and working in Preview is still possible.
    assert other.request("sel.get").result["count"] == 3
