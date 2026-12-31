"""The facts a review of the board works from: one read of a site's jobs, skills, blueprints and stock.

`World` answers by name what a task says in words (a product, a character, a place). `gather` reads it
all live, through the industry plugin's site snapshot; nothing here writes."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any, Callable, Iterable

# The board's activity names -> the operation file's.
SITE_ACTIVITY = {"material efficiency research": "research_material", "time efficiency research": "research_time"}


@dataclass
class World:
    now: datetime
    tz: tzinfo
    windows: list[tuple[int, int]]              # finish windows in minutes after local midnight
    snap: Any                                   # industry.production_data.Snapshot
    op: Any
    site: Any
    names: Mapping[int, str]                    # item names by type id
    recipes: Mapping[int, Any]                  # by product
    by_blueprint: Mapping[int, Any]
    invention: Mapping[str, Any]
    places: Mapping[int, tuple[str, ...]]       # the names a location is known by
    pool_owners: frozenset[str]                 # the site's owners, as the snapshot names them
    colonies: list[dict] | None = None          # `colonies --pads` rows; None: not read
    characters: Mapping[str, int] = field(default_factory=dict)     # by casefolded name

    def __post_init__(self):
        self._ids = {name.casefold(): type_id for type_id, name in self.names.items()}

    def type_id(self, name: str) -> int | None:
        return self._ids.get(name.strip().casefold())

    def type_name(self, type_id: int) -> str:
        if type_id in self.names:
            return self.names[type_id]
        recipe = self.by_blueprint.get(type_id)         # an invented blueprint is on no market list
        return f"{self.names.get(recipe.product_id, recipe.product_id)} Blueprint" if recipe else f"type {type_id}"

    def character(self, name: str) -> int | None:
        return self.characters.get(name.strip().casefold())

    def invented_from(self, blueprint_type: int) -> tuple[int, Mapping] | None:
        """(the blueprint type an invention starts from, its data) for an invented blueprint."""
        return next(((int(source), row) for source, row in self.invention["blueprints"].items()
                     if any(int(p[0]) == blueprint_type for p in row["p"])), None)

    def input_types(self) -> set[int]:
        """Every item some job uses: materials, datacores and decryptors."""
        return ({t for recipe in self.recipes.values() for t in recipe.materials}
                | {int(t) for row in self.invention["blueprints"].values() for t in row["m"]}
                | {int(t) for t in self.invention["decryptors"]})

    # -- places -------------------------------------------------------------------------------------

    def place_name(self, location_id: int) -> str:
        return next(iter(self.places.get(location_id) or ()), f"location {location_id}")

    @staticmethod
    def _destination(text: str) -> str:
        return re.split(r"\s+to\s+|\s*(?:->|→)\s*", text.strip())[-1].casefold().removeprefix("the ")

    def spelled_out(self, text: str) -> bool:
        """Whether a place is the whole name of a known location. Part of a name, such as a system's, can
        also mean places that are not known yet."""
        wanted = self._destination(text)
        return any(n.casefold() == wanted for names in self.places.values() for n in names)

    def places_named(self, text: str) -> set[int]:
        """The locations a task's place can mean; for "A to B" that is B."""
        wanted = self._destination(text)
        if not wanted:
            return set()
        exact = {i for i, names in self.places.items() if any(n.casefold() == wanted for n in names)}
        return exact or {i for i, names in self.places.items() if any(wanted in n.casefold() for n in names)}

    def job_place(self, text: str, activity: str) -> int | None:
        """Where a job is installed: the place named, else where the site does this activity."""
        home = self.op.facility(self.site.facility_for(SITE_ACTIVITY.get(activity, activity))).location_id
        if not text.strip():
            return home
        found = self.places_named(text)
        return next(iter(found)) if len(found) == 1 else home if home in found else None

    def material_multiplier(self, location_id: int, activity: str) -> float:
        """What the operation file says the structure takes off; nothing for one it does not know."""
        known = next((f for f in self.op.facilities.values() if f.location_id == location_id), None)
        return known.material_multiplier(SITE_ACTIVITY.get(activity, activity)) if known else 1.0


def job_rows(world: World) -> list[dict]:
    """The snapshot's jobs as `board.match_jobs` reads them."""
    from ..industry.jobs import ACTIVITY
    who = world.snap.characters
    return [{"job_id": j["job_id"], "installer": who.get(j.get("installer_id")), "activity": ACTIVITY.get(j["activity_id"]),
             "product": world.type_name(j.get("product_type_id") or j["blueprint_type_id"]), "runs": j["runs"],
             "start": j.get("start_date"), "end": j.get("end_date"), "status": j.get("status")} for j in world.snap.jobs]


def gather(tasks: Iterable[Mapping[str, Any]], *, site_name: str | None, now: Callable[[], datetime],
           timezone_name: str | None, windows: str | None, runner) -> World:
    """Read everything the open `tasks` need. Raises RuntimeError when the site cannot be read at all."""
    from concurrent.futures import ThreadPoolExecutor

    from .. import alphadata, esi, localtime, operation, sso
    from ..industry import production_data, recipes
    tasks = [t for t in tasks if t["status"] == "open"]
    op = operation.load()
    site = op.site(site_name)
    if site is None:
        raise RuntimeError("a review needs a site in the operation file: neworks operation template")
    known = {(row.get("character_name") or "").casefold(): int(row["character_id"]) for row in sso.list_characters()}
    ours = {name.casefold() for name in (*site.characters, *site.readers)}
    others = tuple(sorted({str(known[who]) for t in tasks if (who := t["who"].casefold()) in known and who not in ours}))
    client = esi.Esi(esi.default_user_agent(sso.load_config()))
    with ThreadPoolExecutor(max_workers=1) as pool:
        colonies = (pool.submit(runner, "colonies", "--pads")
                    if any(t["done_when"] == "refilled" for t in tasks) else None)
        snap = production_data.read_site(client, site, extra_characters=others)
        pads = colonies.result()[0] if colonies else None
    names = {int(i): name for group in alphadata.market_types()["groups"].values() for i, name in group["types"].items()}
    materials = alphadata.blueprint_materials()
    places = {f.location_id: tuple(n for n in (f.label, f.name) if n) for f in op.facilities.values() if f.location_id}
    world = World(now=now(), tz=localtime.zone(timezone_name), windows=localtime.parse_windows(windows) if windows else [],
                  snap=snap, op=op, site=site, names=names, recipes=recipes.recipe_index(materials),
                  by_blueprint=recipes.recipes_by_blueprint(materials), invention=alphadata.blueprint_invention(),
                  places=places, pool_owners=_pool(site, snap, known), colonies=(pads or {}).get("colonies"),
                  characters=known)
    if not all(world.spelled_out(t["place"]) for t in tasks if t["place"]):
        world.places = {**_structure_names(client, snap), **places}
    return world


def _pool(site, snap, known: Mapping[str, int]) -> frozenset[str]:
    if site.owner != "personal":
        return frozenset(o for o in {a["owner"] for a in snap.assets} | {b["owner"] for b in snap.blueprints}
                         if o.startswith("corp:"))
    return frozenset(f"char:{known[name.casefold()]}" for name in site.characters if name.casefold() in known)


def _structure_names(client, snap) -> dict[int, tuple[str, ...]]:
    """The names of every place something is held at or a job runs at, as far as a character may see them."""
    from .. import esi, sso, universe
    ids = {a["root"] for a in snap.assets} | {b["root"] for b in snap.blueprints} | {
        j["facility_id"] for j in snap.jobs if j.get("facility_id")}
    rows = [{"location_id": i, "location_type": "station" if i <= esi.INT32_MAX else "other"} for i in sorted(ids)]
    found: dict[int, tuple[str, ...]] = {}
    for character_id in snap.characters:
        left = [row for row in rows if row["location_id"] not in found]
        if not left:
            break
        try:
            token = sso.get_access_token(character_id)["access_token"]
        except (RuntimeError, KeyError, OSError):
            continue
        for i, place in universe.resolve_locations(client, left, token=token).items():
            if place.kind in ("station", "structure") and not re.fullmatch(r"(structure|location|station) \d+", place.name):
                found[i] = (place.name,)
    return found
