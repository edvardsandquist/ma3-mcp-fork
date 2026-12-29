"""What the simulated console and the general tests need to know about cloning."""

import json
import re
from dataclasses import replace

from ma3_mcp import server

# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {"ma3_clone": ["1", "9"]}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = {"mergelowpriority", "mergehighpriority", "overwrite", "nodependencies"}

RELATIVE = 0.5


def allowed(console):
    console.global_vars.data["MCP_SETUP"] = "yes"


def cloned(console):
    allowed(console)
    return json.loads(server.ma3_clone("1", "101", "Sequence 1 Cue 1 + Group 40"))["change_id"]


FAULTS |= {
    "clone": (allowed, lambda _: json.loads(server.ma3_clone("1", "101", "Sequence 1 Cue 1 + Group 40"))),
    "undo of a clone": (cloned, lambda change: json.loads(server.ma3_undo_change(change))),
}


class Step:
    """A clone in the list of what Oops takes back."""

    def __init__(self, console, label):
        self.label, self.back = label, []
        for g in console.pool.Groups._kids:
            self.back.append((g, {"fids": list(g.fids), "grid": g.grid}))
        for w in console.pool.Worlds._kids:
            self.back.append((w, {"fids": w.fids and list(w.fids)}))
        for pool in console.pool.PresetPools._kids:
            for p in pool._kids:
                self.back.append((p, {"fixtures": p.fixtures, "data": p.data}))
        for part in parts(console):
            self.back.append((part, {"values": dict(part.values)}))
        # The trap: whole objects come back, also what somebody else set in them since then.
        cues = {id(c): c for s in console.pool.Sequences._kids for c in s.cues}.values()
        for h in [*cues, *parts(console), *(h for h, _ in list(self.back) if h.kind in ("Group", "Preset"))]:
            fields = ("own_name", "note", "trigger", "trigger_time", "command") if h in cues or hasattr(h, "times") else ("name",)
            self.back.append((h, {name: getattr(h, name) for name in fields if hasattr(h, name)} | {"_props": dict(h._props)}))
            if hasattr(h, "times"):
                self.back.append((h, {"times": dict(h.times)}))

    def restore(self):
        for h, fields in self.back:
            for name, v in fields.items():
                setattr(h, name, v)


def parts(console):
    return {id(p): p for s in console.pool.Sequences._kids for c in s.cues for p in c._kids}.values()


def rows_of(console, preset):
    """{channel: value} of what a preset holds for single fixtures, {} for one that is for all of a type."""
    rows = preset.rows()
    return {ui: v for ui, (v, _) in rows.items()} if all(scope == 1 for _, scope in rows.values()) else {}


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""
    from fake_ma3 import Handle

    add = console._add

    def fixture(f):
        f._props.setdefault("fixturetype", re.sub(r" [\d.]+$", "", f.name))
        return add(f)

    console._add = fixture
    lua = console.lua.globals()
    close_undo, command_object = lua["CloseUndo"], lua["CmdObj"]

    def close(undo):
        close_undo(undo)
        if getattr(undo, "clone", None):
            console.station.undo[-1] = undo.clone

    def cmd_obj():
        line, undos = command_object(), Handle(console, 1, "Undos")
        line._kids, undos._kids = [undos], [Handle(console, i, getattr(step, "label", "Something")) for i, step in enumerate(console.station.undo, 1)]
        return line

    lua["CloseUndo"], lua["CmdObj"] = close, cmd_obj
    console.saved_at = None
    lua["NeedShowSave"] = lambda: console.saved_at is None or any(
        re.match("(Store|Set|Copy|Move|Clone|Delete|Label|Assign|Oops)", text) for *_, text in console.commands[console.saved_at:])


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    if word == "saveshow":
        name = re.fullmatch(r'"(.+)"', rest)  # the trap: without one it is another show from now on
        console.socket._props["showfile"] = name[1] if name else "NoConfirmation"
        console.saved_at = len(console.commands)
    if word == "oops" and user.undo and isinstance(user.undo[-1], Step) and not (user is console.station and console.open_undo):
        console._asks(text, options)
        user.undo.pop().restore()
        return None
    if word == "clone":
        console._asks(text, options)
        if user is console.station and console.open_undo and not getattr(console.open_undo[-1], "clone", None):
            console.open_undo[-1].clone = Step(console, console.open_undo[-1].name)
        return clone(console, rest, options)
    return NotImplemented


def scope_of(console, text):
    """Groups, worlds, presets and cue parts. The trap: nothing at all is said about objects that do not exist."""
    pool, kind, out = console.pool, None, []
    presets = [(p.no, q) for p in pool.PresetPools._kids for q in p._kids]
    if text is None:
        return [*pool.Groups._kids, *pool.Worlds._kids, *(q for _, q in presets), *parts(console)]
    for piece in text.split("+"):
        word, item = re.fullmatch(r"\s*([a-z]+ )?\s*(.+?)\s*", piece, re.I).groups()
        kind = word.strip().lower() if word else kind
        if kind == "sequence":
            m = list(re.fullmatch(r"(\d+)(?: thru (\d+))?(?: cue ([\d.]+)(?: thru ([\d.]+))?)?", item, re.I).groups())
            if "+" in text:
                m[2] = None  # the trap: next to anything else it is the whole sequence
            for s in pool.Sequences._kids:
                if int(m[0]) <= s.no <= int(m[1] or m[0]):
                    out += [p for c in s.cues if not m[2] or float(m[2]) * 1000 <= c.no <= float(m[3] or m[2]) * 1000 for p in c._kids]
        elif kind == "preset":
            no, _, single = item.lower().partition(".")
            low, _, high = single.partition(" thru ")
            if "." not in high:  # the trap: with the pool in the second number nothing happens, without a word
                out += [q for p, q in presets if p == int(no) and (not low or int(low) <= q.no <= int(high or low))]
        else:
            low, _, high = item.lower().partition(" thru ")
            out += [h for h in {"group": pool.Groups, "world": pool.Worlds}[kind]._kids if int(low) <= h.no <= int(high or low)]
    return list({id(h): h for h in out}.values())


def clone(console, rest, options):
    """As measured on onPC 2.5.1."""
    from fake_ma3 import Part, Preset, other_half
    m = re.fullmatch(r"(.+?) at (.+?)(?: if (.+))?", rest, re.I)
    sources, targets = console._resolve_selection(m[1]), console._resolve_selection(m[2])
    pairs = [(console.fixtures[sources[i % len(sources)]], console.fixtures[t]) for i, t in enumerate(targets)]
    high, over = "mergehighpriority" in options, "overwrite" in options

    def family(f, path=()):
        yield from (((path, a), ui) for a, ui in zip(f.attributes, f.channels))
        for n, child in enumerate(f._kids):
            yield from family(child, (*path, n))

    channels = []  # (channel of the source or None, channel of the target)
    for s, t in pairs:
        at = dict(family(s))
        named = {a: ui for (_, a), ui in reversed(at.items())}
        channels += [(at.get(key, named.get(key[1])), ui) for key, ui in family(t)]

    def merge(rows, new=lambda v, ui: v):
        out = dict(rows)
        for s, t in channels:
            there = t in rows or t + RELATIVE in rows
            for half in (0, RELATIVE):
                v = rows.get(s + half) if s is not None else None
                if v and (high or over or not there):
                    out[t + half] = new(v, t + half)
                elif over:
                    out.pop(t + half, None)
        return out

    todo, done = scope_of(console, m[3]), set()
    while todo:
        h = todo.pop(0)
        if id(h) in done:
            continue
        done.add(id(h))
        if isinstance(h, Part):
            if "nodependencies" not in options:
                used = [v.preset for s, _ in channels if s is not None for ui in (s, other_half(s)) if (v := h.values.get(ui)) and v.preset]
                for p in used:  # they get the target before its values are linked to them
                    todo.insert(0, p)
                h.values = merge(h.values)
            else:
                def linked(v, ui):
                    return not v.preset or not (rows := rows_of(console, v.preset)) or ui in rows

                h.values = merge(h.values, lambda v, ui: v if linked(v, ui) else replace(v, preset=None))
        elif isinstance(h, Preset):
            if rows := rows_of(console, h):
                h.data = {ui: (v, 1) for ui, v in merge(rows).items()}
                h.fixtures = sorted({console.channels[int(ui)][0].owner.fid for ui in h.data})
        elif h.fids is not None:
            had, h.fids = set(h.fids), list(h.fids)
            grid = dict(h.places()) if h.kind == "Group" else {}
            for s, t in pairs:
                if s.fid in had and t.fid not in had:
                    h.fids.append(t.fid)
                    if grid:
                        grid[t.index] = grid[s.index]
                elif over and s.fid not in had and t.fid in had:
                    h.fids.remove(t.fid)
                    grid.pop(t.index, None)
            if h.kind == "Group":
                h.grid = grid


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return None


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    pool = console.pool
    return ([(g.no, sorted(g.fids)) for g in pool.Groups._kids], [(w.no, w.fids and sorted(w.fids)) for w in pool.Worlds._kids],
            [(p.no, q.no, {ui: v.shown for ui, v in rows_of(console, q).items()}) for p in pool.PresetPools._kids for q in p._kids])
