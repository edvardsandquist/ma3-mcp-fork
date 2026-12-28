"""Turns the answers of the plugin into short JSON for the model."""

import json
import re
from typing import Any, Iterable, Union

# Fields that only this server needs.
_INTERNAL = {"k", "print", "prints", "sf", "patch_index", "ui_index", "linked"}
_CUE_NUMBERS = {"cue", "current_cue", "last_cue", "from_cue"}
_FIXTURE_LISTS = {"fixtures", "fixtures_without_values"}
# Fields of a value that are shown once for all attributes of a look.
_COMMON = ("preset", "relative_preset", "from_cue", "recipe", "owner", "user", "active", "fade", "delay")
# What a person wants to read first. The plugin sends the fields in alphabetical order.
_FIRST = ("connected", "sequence", "sequence_name", "cue", "part", "preset", "fid", "no", "id", "name", "action", "trigger",
          "fade_in", "fade_out", "delay_in", "delay_out")
_ORDER = {key: place for place, key in enumerate(_FIRST)}

Label = Union[int, float, str]


def number(text: Any) -> Any:
    """'1' -> 1, '1.5' -> 1.5; anything else stays as it is."""
    if not isinstance(text, str):
        return text
    try:
        value = float(text)
    except ValueError:
        return text
    return int(value) if value.is_integer() else value


def fixture_ranges(labels: Iterable[Label]) -> str:
    """
    A selection that MA3 and the tools understand: [1, 2, 3, 7, "201.1"] -> "1 Thru 3 + 7 + 201.1".
    For a range of cells MA3 only takes the last number: "201.1 Thru 3".
    """
    names: list[str] = []
    numbers: dict[tuple[int, ...], list[int]] = {}  # (201,): [1, 2] for the cells 201.1 and 201.2
    for label in dict.fromkeys(labels):
        if re.fullmatch(r"\d+(\.\d+)*", str(label)):
            *parent, last = map(int, str(label).split("."))
            numbers.setdefault(tuple(parent), []).append(last)
        else:
            names.append(f'"{label}"')

    parts = []
    for parent in sorted(numbers, key=lambda p: (bool(p), p)):
        def text(n: int) -> str:
            return ".".join(map(str, (*parent, n)))

        run: list[int] = []
        for n in [*sorted(numbers[parent]), None]:
            if run and n is not None and n == run[-1] + 1:
                run.append(n)
                continue
            parts += [f"{text(run[0])} Thru {run[-1]}"] if len(run) > 2 else [text(r) for r in run]
            run = [n] if n is not None else []
    return " + ".join(parts + names)


def _content(row: dict[str, Any]) -> Any:
    """
    What a channel has: 50, "release" (what tracks in from earlier cues ends here), or more than
    that, for example {"value": 50, "relative": 5} or {"steps": [...], "speed": 60}.
    """
    value = "release" if row.get("release") else row.get("value")
    relative = "release" if row.get("relative_release") else row.get("relative")
    more = {key: v for key, v in (("steps", row.get("steps")), ("speed", row.get("speed")), ("relative", relative)) if v is not None}
    if not more:
        return value
    return {**({"value": value} if value is not None else {}), **more}


def group_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Puts fixtures that hold the same values together.

    Rows are single channels: {"fixture": 1, "attribute": "Dimmer", "value": 50, "preset": "1.2 Half"}.
    The result has one entry per look: {"fixtures": "1 Thru 10", "preset": ..., "attributes": {...}}.
    """
    looks: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        common = {key: row[key] for key in _COMMON if key in row}
        if common.get("active") is True:
            del common["active"]  # the normal case
        if "from_cue" in common:
            common["from_cue"] = number(common["from_cue"])
        key = (str(row.get("fixture")), json.dumps(common, sort_keys=True))
        look = looks.setdefault(key, {"label": row.get("fixture", row.get("name")), "common": common, "attributes": {}})
        look["attributes"][row["attribute"]] = _content(row)

    groups: dict[str, dict[str, Any]] = {}
    for look in looks.values():
        key = json.dumps([look["common"], look["attributes"]], sort_keys=True)
        groups.setdefault(key, {**look, "labels": []})["labels"].append(look["label"])
    return [{"fixtures": fixture_ranges(g["labels"]), **g["common"], "attributes": g["attributes"]} for g in groups.values()]


def clean(value: Any) -> Any:
    """Drops internal fields and shows cue numbers as numbers."""
    if isinstance(value, list):
        return [clean(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, v in value.items():
        if key in _INTERNAL or v is None:
            continue
        if key in _CUE_NUMBERS:
            out[key] = number(v)
        elif key == "tracks_into" and isinstance(v, list) and v:
            # These cues are next to each other, apart from rare cases with tracking distances.
            out[key] = {"from_cue": number(v[0]), "to_cue": number(v[-1]), "cues": len(v)}
        elif key in _FIXTURE_LISTS and isinstance(v, list) and not any(isinstance(x, dict) for x in v):
            out[key] = fixture_ranges(v)
        elif key == "rows":
            out["values_stored" if "values" in value else "values"] = group_rows(v)
        else:
            out[key] = clean(v)
    return dict(sorted(out.items(), key=lambda item: _ORDER.get(item[0], len(_ORDER))))


def to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
