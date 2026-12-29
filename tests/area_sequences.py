"""What the simulated console and the general tests need to know about sequences and the order of cues."""

import json
import re
from dataclasses import replace

import fake_ma3 as fake  # it imports this file at its start, so its names are only there later

from ma3_mcp import server


def call(tool, *args, **options):
    return json.loads(tool(*args, **options))


def _undo(change):
    return call(server.ma3_undo_change, change)


def _changed(tool, *args, **options):
    return lambda console: call(tool, *args, **options)["change_id"]


def _on_executor(console):
    console.operator.cmd("Assign Sequence 5 At Page 1.201")


def _deleted(console):
    _on_executor(console)
    return call(server.ma3_delete_sequence, 5, override=True)["change_id"]


# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {
    "ma3_move_cues": [2, 7],
    "ma3_copy_cues": [2, 7],
    "ma3_delete_sequence": [5],
    "ma3_create_sequence": [],
    "ma3_set_sequence": [1],
}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {
    "move a cue": (None, lambda _: call(server.ma3_move_cues, 2, 7, override=True)),
    "renumber": (None, lambda _: call(server.ma3_move_cues, "1 Thru", 2, 1, override=True)),
    "undo of a move": (_changed(server.ma3_move_cues, "2 Thru 3", 7, override=True), _undo),
    "copy cues": (None, lambda _: call(server.ma3_copy_cues, "2 Thru 3", 7)),
    "copy over a cue": (None, lambda _: call(server.ma3_copy_cues, 2, 4.5, override=True)),
    "undo of a copy": (_changed(server.ma3_copy_cues, 2, 4.5, override=True), _undo),
    "create a sequence": (None, lambda _: call(server.ma3_create_sequence, 7, "New", settings={"tracking": False})),
    "copy a sequence": (None, lambda _: call(server.ma3_create_sequence, 7, copy_from=1)),
    "set a sequence": (None, lambda _: call(server.ma3_set_sequence, 5, "New", {"tracking": False, "speed_master": "Speed2"})),
    "undo of settings": (_changed(server.ma3_set_sequence, 5, "New", {"priority": "HTP"}), _undo),
    "delete a sequence": (_on_executor, lambda _: call(server.ma3_delete_sequence, 5, override=True)),
    "undo of a deleted sequence": (_deleted, _undo),
}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = set()

YESNO = ("Yes", "No")
SCALE = ("One", *(f"{way}{2 ** i}" for way in ("Mul", "Div") for i in range(1, 9)))
CHOICES = {
    **dict.fromkeys(("autostart", "autostop", "autofix", "autostomp", "releasefirstcue", "softltp", "xfadereload", "swapprotect", "killprotect",
                     "useexecutortime", "offwhenoverridden", "autoprepos", "wraparound", "speedfromrate", "tracking", "includelinklastgo",
                     "prefercueappearance"), YESNO),
    "cuecommand": ("Enabled", "Force No", "Force Yes"), "xfademode": ("AB", "Split"),
    "sequmib": ("Enabled", "Never", "Force Early", "Force UponGo", "Force Late"), "sequmibmode": ("None", "Early", "UponGo", "Late"),
    "restartmode": ("First Cue", "Current Cue", "Next Cue"), "mastergomode": ("None", "Go", "On", "Top"),
    "priority": ("Super", "Swap", "HTP", "Highest", "High", "LTP", "Low", "Lowest"), "ratescale": SCALE, "speedscale": SCALE,
    "playbackmaster": ("None", *(f"Playback{i}" for i in range(1, 51))), "ratemaster": ("None", *(f"Speed{i}" for i in range(1, 16))),
    "speedmaster": ("None", "BPM", *(f"Speed{i}" for i in range(1, 16))),
}
OFF = ("autofix", "autoprepos", "autostomp", "xfadereload", "swapprotect", "killprotect", "speedfromrate", "prefercueappearance")
DEFAULTS = {key: "No" if key in OFF else "None" if key == "speedmaster" else values[0] for key, values in CHOICES.items() if key not in ("tracking", "priority")} | {"note": ""}


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    add = console.add_sequence

    def add_sequence(no, name=""):
        s = add(no, name)
        s._props = DEFAULTS | s._props
        s.GetReferences = lambda *_: _references(console, s)
        return s

    def create(_, no, kind, undo=None):
        """Unlike Store Sequence it takes along nothing that is in the programmer."""
        assert kind == "Sequence" and undo in console.open_undo
        console.oops.append((undo.name, f"Create Sequence {no}"))
        console.add_sequence(int(no))

    console.add_sequence = add_sequence
    console.pool.Sequences.Create = create


def _references(console, s):
    """What uses a sequence. While it runs there are also outputs."""
    executors = [e for p in console.pool.Pages._kids for e in p._kids if e.target is s]
    shared = [q for q in console.pool.Sequences._kids if q is not s and q._kids is s._kids]
    return console.table([*executors, *shared, *([fake.Handle(console, 1, kind="Output")] if s.running else [])])


def _cue_copy(console, cue, seq):
    c = fake.Cue(console, cue.no, seq)
    for name in ("trigger", "trigger_time", "release", "breaks", "asserts", "allow_duplicates", "note"):
        setattr(c, name, getattr(cue, name))
    for p in cue._kids:
        q = c.add_part(p.no)
        q.own_name, q.times, q.command, q.tracking_distance = p.own_name, dict(p.times), p.command, p.tracking_distance
        q.values = {ui: replace(v) for ui, v in p.values.items()}
    return c


def _move(console, rest):
    """
    The cue stays the same object, and nothing is written into other cues. The trap: a cue that has the
    number already gets the next higher one, without a word.
    """
    source, _, target = rest.partition(" At ")
    (no, k, part), (to_no, to, _) = console._cue_address(source), console._cue_address(target)
    seq, to_seq = console.sequence(no), console.sequence(to_no)
    cue = seq and seq.cue(k / 1000)
    if not cue or part is not None:
        raise fake.CommandError("Illegal source list")
    if not to_seq:
        raise fake.CommandError("Object not found")
    if seq._locked or to_seq._locked:
        raise fake.CommandError("Object locked")
    shared = seq._kids is to_seq._kids
    assert shared or not any(s.running and s.current is cue for s in console.pool.Sequences._kids), "nobody knows what happens to the running cue"
    seq._kids.remove(cue)
    pushed, at = cue, to
    while pushed:
        there = to_seq.cue(at / 1000)
        pushed.no, pushed, at = at, there, at + 1
    cue._parent = to_seq
    to_seq._kids.append(cue)
    to_seq._kids[2:] = sorted(to_seq._kids[2:], key=lambda c: c.no)


def _copy(console, no, to_no):
    source = console.sequence(no)
    if not source:
        raise fake.CommandError("Illegal source list")
    assert not console.sequence(to_no), "nobody knows what happens to a sequence that is there"
    s = console.add_sequence(to_no)
    if source.name != f"Sequence {no}":
        s.name = _free_name(console, source.name, s)
    s._props, s.tracking = dict(source._props), source.tracking
    s._kids[0].trigger, s._kids[0].trigger_time = source._kids[0].trigger, source._kids[0].trigger_time
    s._kids[2:] = [_cue_copy(console, c, s) for c in source.cues]


def _free_name(console, name, own):
    """The trap: a name that another sequence has gets a number."""
    taken = {s.name for s in console.pool.Sequences._kids if s is not own}
    return next(n for n in (name, *(f"{name}#{i}" for i in range(2, 99))) if n not in taken)


def _delete(console, no):
    """Also while it runs. Its executors disappear, but not cues that another sequence has too."""
    s = console.sequence(no)
    if not s:
        raise fake.CommandError("Object not found")
    if s._locked:
        raise fake.CommandError("Object locked")
    console.pool.Sequences._kids.remove(s)
    s._valid = s.running = False
    if not any(q._kids is s._kids for q in console.pool.Sequences._kids):
        for h in (h for c in s.cues for h in (c, *c._kids)):
            h._valid = False
    for page in console.pool.Pages._kids:
        page._kids = [e for e in page._kids if not (isinstance(e, fake.Executor) and e.target is s)]


def _set(console, no, name, value):
    s, key = console.sequence(no), name.lower()
    if not s:
        raise fake.CommandError("Object not found")
    if s._locked:
        raise fake.CommandError("Object locked")
    if console.quirks.ignore_set:
        return
    if key == "name":
        s.name = _free_name(console, fake.clean_name(value), s)
    elif key == "note":
        s._props[key] = value
    elif key not in CHOICES:
        raise fake.CommandError("Illegal property")
    elif value not in CHOICES[key]:
        if key.endswith("master"):  # The trap: OK, but nothing happens.
            return
        raise fake.CommandError("Illegal value")
    elif key == "tracking":
        s.tracking = value
    else:
        s._props[key] = value


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    whole = re.fullmatch(r"sequence (\d+)(?: at sequence (\d+))?", rest, re.I)
    if word == "move":
        console._asks(text, options)
        return _move(console, rest)
    if word == "copy" and whole and whole[2]:
        console._asks(text, options)
        return _copy(console, int(whole[1]), int(whole[2]))
    if word == "delete" and whole and not whole[2]:
        console._asks(text, options)
        return _delete(console, int(whole[1]))
    if word == "set" and (m := re.fullmatch(r'sequence (\d+) property "(\w+)" "([^"]*)"', rest, re.I)):
        return _set(console, int(m[1]), m[2], m[3])
    return NotImplemented


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return None


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    return {s.no: ({key: s._props[key] for key in DEFAULTS}, s._props["priority"], s.tracking) for s in console.pool.Sequences._kids if s.no < 9900}
