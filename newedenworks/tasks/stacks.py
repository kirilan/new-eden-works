"""Who holds the materials and blueprints at each place the site works at.

A crew of personal characters passes one stack from installer to installer, so the question before a session
is whose hangar it is in. `stacks` answers it per place from the same snapshot a review reads. ESI reads
each character's assets at its own time: right after a hand-over the stack can show at two characters
(then the later read is right) or at none. Every holder therefore carries the time of its read, and an
install there after it is named, because the installer had the stack in hand."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Iterable, Mapping

from .board import ACTIVITIES
from .world import World

HANGAR = {"Hangar"}
PARKED = {"Deliveries", "Unlocked", "Locked", "AutoFit"}     # Deliveries, or inside a container
FEW = 3                 # fewer input types than this, and no blueprint, is a leftover rather than the stack
SAME_TYPES, SAME_UNITS = 0.6, 0.5
LOST = {"cancelled", "reverted"}


def stacks(world: World, tasks: Iterable[Mapping[str, Any]]) -> list[dict]:
    """[{place, activities, holders: [{who, inputs, blueprints, parked, read}], installed: {who, at}|None}]:
    the places of the site in the order of `ACTIVITIES`, then the ones only a task names."""
    places: dict[int, list[str]] = {}
    for activity in ACTIVITIES:
        _note(places, world.job_place("", activity), activity)
    for task in tasks:
        if task["status"] == "open" and task["kind"] == "job":
            _note(places, world.job_place(task["place"], task["activity"]), task["activity"])
    held = _held(world)
    return [{"place": world.place_name(place), "activities": activities, "holders": _holders(world, held[place]),
             "installed": _last_install(world, place)} for place, activities in places.items()]


def _note(places: dict[int, list[str]], place: int | None, activity: str) -> None:
    if place is not None and activity not in places.setdefault(place, []):
        places[place].append(activity)


def _held(world: World) -> dict[int, dict[str, dict]]:
    """{place: {owner: {inputs: units by type, parked: types not in the item hangar, blueprints: idle ones}}}"""
    out: dict[int, dict[str, dict]] = defaultdict(
        lambda: defaultdict(lambda: {"inputs": Counter(), "parked": set(), "blueprints": 0, "parked_blueprints": 0}))
    inputs = world.input_types()
    for asset in world.snap.assets:
        flag = asset.get("location_flag") or ""
        # What is fitted to a ship or in its hold is not part of the stack.
        if asset["owner"] not in world.pool_owners or asset["type_id"] not in inputs or not (
                flag in HANGAR | PARKED or flag.startswith("CorpSAG")):
            continue
        row = out[asset["root"]][asset["owner"]]
        row["inputs"][asset["type_id"]] += max(0, asset.get("quantity") or 0)
        if flag in PARKED:
            row["parked"].add(asset["type_id"])
    busy = {j.get("blueprint_id") for j in world.snap.jobs if j.get("status") not in LOST | {"delivered"}}
    for b in world.snap.blueprints:
        if b["owner"] in world.pool_owners and b["item_id"] not in busy:
            row, count = out[b["root"]][b["owner"]], max(1, b.get("quantity") or 1)
            row["blueprints"] += count
            row["parked_blueprints"] += count if b.get("flag") in PARKED else 0
    return out


def _holders(world: World, held: Mapping[str, dict]) -> list[dict]:
    read = {d["owner"]: d["as_of"] or "" for d in world.snap.documents if d["section"] == "assets"}
    rows = {owner: row for owner, row in held.items() if row["blueprints"] or len(row["inputs"]) >= FEW}
    for owner, row in list(rows.items()):
        if any(read.get(later, "") > read.get(owner, "") and _passed_on(row["inputs"], held[later]["inputs"])
               for later in held if later != owner):
            del rows[owner]
    out = []
    for owner, row in sorted(rows.items(), key=lambda kv: (-len(kv[1]["inputs"]) - kv[1]["blueprints"], kv[0])):
        things, parked = len(row["inputs"]) + row["blueprints"], len(row["parked"]) + row["parked_blueprints"]
        kind, _, ident = owner.partition(":")
        out.append({"who": world.snap.characters.get(int(ident), owner) if kind == "char" else "the corporation",
                    "inputs": len(row["inputs"]), "blueprints": row["blueprints"], "parked": parked * 2 > things,
                    "read": read.get(owner) or None})
    return out


def _passed_on(earlier: Counter, later: Counter) -> bool:
    """Whether a list read later shows (about) the same stack as one read earlier."""
    same = sum(later[t] >= SAME_UNITS * units for t, units in earlier.items() if units)
    return len(earlier) >= FEW and same >= SAME_TYPES * len(earlier)


def _last_install(world: World, place: int) -> dict | None:
    jobs = [j for j in world.snap.jobs if j.get("facility_id") == place and j.get("status") not in LOST and j.get("start_date")]
    if not jobs:
        return None
    last = max(jobs, key=lambda j: j["start_date"])
    return {"who": world.snap.characters.get(last.get("installer_id"), "somebody else"), "at": last["start_date"]}
