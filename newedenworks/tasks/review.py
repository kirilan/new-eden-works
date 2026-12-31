"""What the open tasks look like against the game right now: which are finished, and better numbers.

`review(tasks, world)` walks the board in the order the work would start and keeps one shared account of
slots, blueprints and materials, so two tasks never count the same copy or the same stack. For every
task it returns a `Finding`:

- `close`: a step whose own condition is met (`board.DONE_WHEN`);
- `clear`: the inputs a task waited for were seen missing before and are there now;
- `changes`: numbers worth taking over (runs, jobs, planned time, hours per run, what it waits for),
  with `reasons`. They are suggestions: the board never changes a plan by itself;
- `notes`: what stands in the way without a better number to offer.

Runs only move for jobs that can be any length: builds from an original, reactions, inventions (up to the
copy's runs). A build from an invented copy lasts what the copy lasts; there only the number of jobs
and the start can change.

Stock is trusted only when it was read after the last install or delivery at that place. Characters' assets are read at
different times and a crew passes one stack along while installing, so in between the same goods can
show twice or not at all. Nothing here reads ESI or the store: `world` gathers, `board` stores.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from .board import iso, parse_iso, parse_needs
from .world import World

RESIZE_SHARE = 0.4                      # a suggestion changes the runs by at most this share
HOURS_OFF = 0.05                        # measured hours differ from the task's by more than this
END_SLACK = timedelta(minutes=15)       # a suggested job ends at least this long before its window closes
STILL_THERE = timedelta(hours=1)        # a slot free this soon after the planned start is waited for
MEASURED_DAYS = 14
REFILL_MARGIN = timedelta(hours=24)     # refilled: nothing runs dry within this time of the planned time
ACTIVITY_IDS = {"manufacturing": 1, "time efficiency research": 3, "material efficiency research": 4,
                "copying": 5, "invention": 8, "reaction": 9}
FROM_ORIGINAL = {3, 4, 5}
LOST = {"cancelled", "reverted"}
DONE = LOST | {"delivered"}


@dataclass
class Finding:
    changes: dict[str, Any] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    close: bool = False
    clear: bool = False
    blocked: bool = False

    def suggest(self, name: str, value: Any, reason: str) -> None:
        self.changes[name] = value
        self.reasons.append(reason)


def review(tasks: Iterable[Mapping[str, Any]], world: World) -> dict[int, Finding]:
    """{task id: Finding} for the open tasks."""
    account = _Account(world)
    open_tasks = [t for t in tasks if t["status"] == "open"]
    found = {t["id"]: Finding() for t in open_tasks}
    # Work that starts first takes slots, copies and materials first; waiting work without a time last.
    order = sorted(open_tasks, key=lambda t: (not t["due"] and bool(t["waiting"]), account.start(t),
                                              t["position"], t["id"]))
    for task in order:
        if task["kind"] == "job":
            _job(task, found[task["id"]], account)
        else:
            _step(task, found[task["id"]], account)
    return found


class _Account:
    """The world's slots, blueprints and stock, with what earlier tasks already took from them."""

    def __init__(self, world: World):
        self.world, self.snap = world, world.snap
        self.jobs = [j for j in self.snap.jobs if j.get("status") not in DONE and j.get("end_date")]
        self.booked: dict[tuple, list[datetime]] = defaultdict(list)      # (character, kind) -> planned ends
        self.made: list[tuple[datetime, int, int, int]] = []              # end, place, type, units on the way
        self.coming: dict[int, datetime] = {}                             # blueprint type -> when a new one is ready
        self.taken: Counter = Counter()
        self.used: dict[int, datetime | None] = {}                        # blueprint -> free again (None: spent)
        self.stock: Counter = Counter()
        self.usable: Counter = Counter()
        self.parked: dict[tuple, Counter] = defaultdict(Counter)          # (place, type) -> units by owner
        self.told: set[int] = set()                                       # places whose parked stock was mentioned
        self.held: Counter = Counter()                                    # (owner, place, type), any character
        for asset in self.snap.assets:
            key, units = (asset["root"], int(asset["type_id"])), max(0, asset.get("quantity") or 0)
            self.held[(asset["owner"], *key)] += units
            if asset["owner"] in world.pool_owners:
                self.stock[key] += units
                if asset.get("usable"):
                    self.usable[key] += units
                else:
                    self.parked[key][asset["owner"]] += units
        self.changed: dict[int, str] = {}         # place -> the last install or delivery there
        for j in self.snap.jobs:
            if j.get("status") not in LOST:
                place = j.get("facility_id")
                self.changed[place] = max(self.changed.get(place, ""), j.get("start_date") or "", j.get("completed_date") or "")
        for j in self.jobs:
            end, aid = parse_iso(j["end_date"]), j["activity_id"]
            recipe = world.by_blueprint.get(j["blueprint_type_id"])
            if aid in (1, 9) and recipe:
                self.made.append((end, j.get("facility_id"), recipe.product_id, recipe.product_qty * j["runs"]))
            elif aid in (5, 8) and j.get("product_type_id"):
                self._expect(j["product_type_id"], end)
        self.blueprints = self._blueprints()

    def _expect(self, blueprint_type: int, end: datetime) -> None:
        self.coming[blueprint_type] = min(end, self.coming.get(blueprint_type, end))

    def _blueprints(self) -> list[dict]:
        """One row per blueprint that can still be used, with the runs left on it."""
        as_of, rows = self.snap.as_of("blueprints") or "", []
        busy = {j["blueprint_id"]: j for j in self.jobs if j.get("blueprint_id")}
        for b in self.snap.blueprints:
            if b["owner"] not in self.world.pool_owners:
                continue
            original = b.get("quantity") != -2
            runs = None if original else (b.get("runs") or 0) - sum(
                j["runs"] for j in self.snap.jobs if j.get("blueprint_id") == b["item_id"] and j["activity_id"] in (1, 8, 9)
                and j.get("status") == "delivered" and (j.get("completed_date") or j.get("end_date") or "") > as_of)
            if runs is not None and runs <= 0:
                continue
            if b["item_id"] in busy:
                self.used[b["item_id"]] = parse_iso(busy[b["item_id"]]["end_date"]) if original else None
            # A stack of originals is one row in ESI, and one job per original.
            for n in range(max(1, b.get("quantity") or 1)):
                rows.append({"id": b["item_id"] if n == 0 else (b["item_id"], n), "type": b["type_id"], "runs": runs,
                             "root": b["root"], "me": b.get("material_efficiency") or 0})
        for j in self.snap.jobs:            # delivered after the blueprints were read: copies not listed yet
            if (j["activity_id"] in (5, 8) and j.get("status") == "delivered" and j.get("product_type_id")
                    and (j.get("completed_date") or j.get("end_date") or "") > as_of):
                self._expect(j["product_type_id"], self.world.now)
        return rows

    # -- time ---------------------------------------------------------------------------------------

    def start(self, task: Mapping[str, Any]) -> datetime:
        return max(self.world.now, parse_iso(task["due"])) if task["due"] else self.world.now

    def window(self, moment: datetime) -> tuple[datetime, datetime] | None:
        """The finish window `moment` falls in, or None."""
        local = moment.astimezone(self.world.tz)
        minute = local.hour * 60 + local.minute
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        for lo, hi in self.world.windows:
            if lo <= minute < hi:
                return midnight + timedelta(minutes=lo), midnight + timedelta(minutes=hi)
        return None

    def fits(self, moment: datetime) -> bool:
        window = self.window(moment)
        return window is not None and moment <= window[1] - END_SLACK

    @staticmethod
    def round_up(moment: datetime) -> datetime:
        return moment + timedelta(seconds=-moment.timestamp() % 300)

    def session(self, moment: datetime) -> datetime:
        """When somebody is there to install from `moment` on: at once inside a window, else the next one."""
        rounded = self.round_up(moment)
        if not self.world.windows or self.window(rounded):
            return rounded
        local = rounded.astimezone(self.world.tz)
        starts = [local.replace(hour=lo // 60 % 24, minute=lo % 60, second=0, microsecond=0) + timedelta(days=day)
                  for day in (0, 1) for lo, _hi in self.world.windows]
        return min(s for s in starts if s >= local)

    def show(self, moment: datetime) -> str:
        return moment.astimezone(self.world.tz).strftime("%a %H:%M")

    # -- slots --------------------------------------------------------------------------------------

    def slots(self, who: int, kind: str, start: datetime) -> tuple[int, list[datetime]] | None:
        """(slots, ends of the jobs still running at `start`), None when the skills or jobs are unknown."""
        from ..industry import jobs as jobs_mod
        levels = self.snap.skills.get(who)
        if levels is None or not self.snap.complete("jobs"):
            return None
        maximum = 1 + sum(levels.get(skill, 0) for skill in jobs_mod.SLOT_SKILLS[kind])
        ends = [parse_iso(j["end_date"]) for j in self.jobs
                if j.get("installer_id") == who and jobs_mod.SLOT_ACTIVITY.get(j["activity_id"]) == kind]
        return maximum, sorted(e for e in ends + self.booked[(who, kind)] if e > start)

    # -- stock --------------------------------------------------------------------------------------

    def trusted(self, section: str, place: int) -> bool:
        """Whether this document was read after the last install or delivery at `place` (see the module's
        docstring)."""
        as_of = self.snap.as_of(section)
        return bool(as_of) and self.changed.get(place, "") <= as_of

    def available(self, place: int, type_id: int, start: datetime) -> int:
        coming = sum(units for end, where, made, units in self.made if where == place and made == type_id and end <= start)
        return self.stock[(place, type_id)] + coming - self.taken[(place, type_id)]

    def hours(self, who: int | None, activity: int, blueprint: int, place: int | None) -> float | None:
        """Median hours per run of this character's recent jobs like it, at this place."""
        from ..industry.production_data import measured_hours
        if who is None or place is None:
            return None
        since = iso(self.world.now - timedelta(days=MEASURED_DAYS))
        return measured_hours([j for j in self.snap.jobs if (j.get("start_date") or "") >= since],
                              who, activity, blueprint, place)


# -- jobs ------------------------------------------------------------------------------------------

@dataclass
class _Plan:
    """One job task being looked at."""
    task: Mapping[str, Any]
    found: Finding
    account: _Account
    activity: int
    recipe: Any
    blueprint: int                  # the blueprint type the job is installed from
    place: int | None
    who: int | None
    left: int
    start: datetime
    runs: int | None
    copies: list[dict] | None = None        # the blueprints it would use; None: not known
    missing: bool = False                   # inputs for not even one job
    partly: bool = False                    # inputs for some of the jobs
    unsure: bool = False                    # something about its inputs could not be checked

    @property
    def waiting(self) -> bool:
        return bool(self.task["waiting"])


def _job(task: Mapping[str, Any], found: Finding, account: _Account) -> None:
    from ..industry import jobs as jobs_mod
    world, activity = account.world, ACTIVITY_IDS[task["activity"]]
    product = world.type_id(re.sub(r"( Blueprint| Reaction Formula)$", "", task["title"], flags=re.IGNORECASE))
    recipe = world.recipes.get(product) if product else None
    if recipe is None:
        found.notes.append(f"no recipe is known for \u201c{task['title']}\u201d, so it was not checked")
        return
    if activity in (1, 9) and recipe.activity != task["activity"]:
        task = {**task, "activity": recipe.activity}         # its installed jobs would never be counted
        activity = ACTIVITY_IDS[recipe.activity]
        found.suggest("activity", recipe.activity, f"{task['title']} is made in a {recipe.activity} job")
    source = world.invented_from(recipe.blueprint_id) if activity == 8 else (recipe.blueprint_id, None)
    if source is None:
        found.notes.append(f"{task['title']} cannot be invented")
        return
    place = world.job_place(task["place"], task["activity"])
    if place is None:
        found.notes.append(f"\u201c{task['place']}\u201d is not a place I can match, so stock and blueprints were not checked")
    plan = _Plan(task, found, account, activity, recipe, source[0], place, world.character(task["who"]),
                 task["jobs"] - task["installed"], account.start(task), task["runs"])
    if task["who"] and plan.who is None:
        found.notes.append(f"{task['who']} is not a stored character, so slots were not checked")
    if place is not None:
        _find_copies(plan)
        _find_materials(plan, _requirements(plan))
    _skills(plan, source[1])
    if plan.waiting:
        if plan.missing or plan.partly or plan.unsure or place is None:
            found.blocked = plan.missing or plan.partly or bool(task.get("blocked"))
            return                       # nothing better to say about a job that cannot start
        if activity in FROM_ORIGINAL:
            return                       # its inputs say nothing about what it waits for
        if task.get("blocked"):
            found.clear = True
            found.notes.append(f"no longer waits for {task['waiting']}: it is there now")
        else:
            found.suggest("waiting", "", "all its inputs are there")
            if not task["due"]:
                return
    elif plan.missing:
        found.blocked = True
        return
    kind = jobs_mod.SLOT_ACTIVITY[activity]
    _find_slots(plan, kind)
    _find_length(plan, kind)


def _requirements(plan: _Plan) -> Mapping[int, int]:
    """What one job of the plan's runs uses."""
    from ..industry import cmd_restock, recipes
    if not plan.runs or plan.activity in FROM_ORIGINAL:
        return {}
    world = plan.account.world
    if plan.activity == 8:
        named = next((d["name"] for d in world.invention["decryptors"].values()
                      if d["name"].casefold() in plan.task["details"].casefold()), None)
        return cmd_restock.invention_requirements(world.invention, plan.recipe.blueprint_id, plan.runs, named)[0]
    me = plan.copies[0]["me"] if plan.copies and plan.activity == 1 else 0
    multiplier = world.material_multiplier(plan.place, plan.task["activity"])
    return {t: recipes.required_quantity(q, plan.runs, me, multiplier) for t, q in plan.recipe.materials.items()}


def _find_copies(plan: _Plan) -> None:
    """The blueprints for the jobs left; suggests the runs or the number of jobs the copies allow."""
    account, found = plan.account, plan.found
    if not account.snap.complete("blueprints"):
        plan.unsure = True
        found.notes.append("blueprints could not be read")
        return
    # Copying and research take an original, an invention a copy, a build or a reaction either.
    wants = {True} if plan.activity in FROM_ORIGINAL else {False} if plan.activity == 8 else {True, False}
    of_type = [b for b in account.blueprints if b["type"] == plan.blueprint and (b["runs"] is None) in wants]
    here = [b for b in of_type if b["root"] == plan.place]

    def free(b: dict) -> bool:
        if b["id"] not in account.used:
            return True
        end = account.used[b["id"]]
        return end is not None and end <= plan.start

    # An original before a copy; of the copies the shortest that is long enough.
    ready = sorted((b for b in here if free(b)), key=lambda b: (b["runs"] is not None, b["runs"] or 0))
    enough = [b for b in ready if b["runs"] is None or b["runs"] >= (plan.runs or 1)]
    if not enough and ready:
        plan.runs = Counter(b["runs"] for b in ready).most_common(1)[0][0]
        found.suggest("runs", plan.runs, f"the copies have {plan.runs} runs")
        enough = [b for b in ready if b["runs"] >= plan.runs]
    if plan.runs is None and enough and enough[0]["runs"] is not None and plan.activity != 8:
        plan.runs = enough[0]["runs"]
    plan.copies = enough[:plan.left]
    for b in plan.copies:
        account.used[b["id"]] = None if b["runs"] is not None else plan.start + timedelta(
            hours=(plan.task["hours_per_run"] or 0) * (plan.runs or 1))
    short = plan.left - len(plan.copies)
    if short <= 0:
        return
    what, many = (("original", "originals") if plan.activity in FROM_ORIGINAL else ("copy", "copies")
                  if plan.activity == 8 else ("blueprint", "blueprints"))
    count = f"{len(plan.copies)} of {plan.left} {many} are there"
    later = sorted(account.used[b["id"]] for b in here if account.used.get(b["id"]))
    elsewhere = Counter(b["root"] for b in of_type if b["root"] != plan.place and free(b))
    plan.missing, plan.partly = not plan.copies, bool(plan.copies)
    if later:
        found.notes.append(f"{count}; the next is in use until {account.show(later[0])}")
    elif plan.blueprint in account.coming:
        found.notes.append(f"{count}; more are being made, ready from {account.show(account.coming[plan.blueprint])}")
    elif elsewhere:
        where, n = elsewhere.most_common(1)[0]
        found.notes.append(f"{count}; {n} at {account.world.place_name(where)}")
    elif not account.trusted("blueprints", plan.place):
        plan.missing, plan.partly, plan.unsure = False, False, True
        found.notes.append(f"{count} in a list from {account.show(parse_iso(account.snap.as_of('blueprints')))}, "
                           "older than the last installs")
    elif plan.copies:
        found.suggest("jobs", plan.task["installed"] + len(plan.copies), f"only {count}")
        plan.left = len(plan.copies)
    elif not plan.waiting:
        found.suggest("waiting", f"a {plan.task['title']} {what}"[:200], f"no {what} is there")


def _find_materials(plan: _Plan, need: Mapping[int, int]) -> None:
    """Take the materials of as many jobs as the stock covers; says what is short for the rest."""
    account, found, world = plan.account, plan.found, plan.account.world
    if not need:
        return
    if not account.snap.complete("assets"):
        plan.unsure = True
        found.notes.append("stock could not be read")
        return
    at_start = {t: account.available(plan.place, t, plan.start) for t in need}
    covered = max(0, min([plan.left, *(at_start[t] // q for t, q in need.items() if q)]))
    for t, q in need.items():
        account.taken[(plan.place, t)] += q * covered
    if covered == plan.left:
        parked = Counter()
        for t, q in need.items():
            if account.usable[(plan.place, t)] < min(q, account.stock[(plan.place, t)]):
                parked[account.parked[(plan.place, t)].most_common(1)[0][0]] += 1
        if parked and plan.place not in account.told:       # one stack: the first task says it for all
            account.told.add(plan.place)
            holder = parked.most_common(1)[0][0]
            name = account.snap.characters.get(int(holder.split(":")[1]), "the corporation")
            found.notes.append(f"the inputs sit in the Deliveries of {name} or in a container there: move them to the "
                               "item hangar first")
        return
    if not account.trusted("assets", plan.place):
        plan.unsure = True
        read = account.show(parse_iso(account.snap.as_of("assets")))
        found.notes.append(f"stock was read {read}, before the last installs there, so it was not judged")
        return
    short = sorted(((q * plan.left - max(0, at_start[t])) / q, q * plan.left - max(0, at_start[t]), t)
                   for t, q in need.items() if at_start[t] < q * plan.left)[::-1]
    names = [f"{units:,} {world.type_name(t)}" for _share, units, t in short]
    text = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    if covered:
        plan.partly = True
        found.notes.append(f"materials for {covered} of {plan.left} jobs; short {text}")
        return
    plan.missing = True
    if plan.waiting:
        found.notes.append(f"short {text}")
    else:
        found.suggest("waiting", text[:200], "its materials are not there")


def _skills(plan: _Plan, invention: Mapping | None) -> None:
    levels = plan.account.snap.skills.get(plan.who) if plan.who else None
    needed = (invention or {}).get("s") if plan.activity == 8 else plan.recipe.skills if plan.activity in (1, 9) else None
    if levels is None or not needed:
        return
    lacking = [f"{plan.account.world.type_name(int(t))} {level}" for t, level in needed.items()
               if levels.get(int(t), 0) < level]
    if lacking:
        plan.found.notes.append(f"{plan.task['who']} lacks {', '.join(lacking)}")


def _find_slots(plan: _Plan, kind: str) -> None:
    account, found = plan.account, plan.found
    known = account.slots(plan.who, kind, plan.start) if plan.who else None
    if known is None:
        return
    maximum, ends = known
    free = max(0, maximum - len(ends))
    if free >= plan.left:
        return
    if free:
        found.notes.append(f"{free} of {plan.left} jobs fit in the {kind} slots; the next is free {account.show(ends[0])}")
        return
    # When all of them fit; more jobs than slots start when every slot is free. Shortly after a planned
    # time somebody is still there, later it is the next session.
    free_at = ends[min(plan.left, len(ends)) - 1]
    when = account.round_up(free_at) if free_at - plan.start <= STILL_THERE else account.session(free_at)
    found.suggest("due", iso(when), f"no {kind} slot is free before {account.show(ends[0])}")
    plan.start = when


def _find_length(plan: _Plan, kind: str) -> None:
    """Hours per run as measured, and runs or a start that let the jobs end when somebody is there."""
    account, found, task = plan.account, plan.found, plan.task
    hours = task["hours_per_run"]
    # A copying job's time follows the runs on each copy, a research job's its level: no hours per run.
    measured = None if plan.activity in FROM_ORIGINAL else account.hours(plan.who, plan.activity, plan.blueprint, plan.place)
    if measured and (not hours or abs(measured - hours) > HOURS_OFF * hours):
        found.suggest("hours_per_run", round(measured, 2),
                      f"measured {measured:.2f} h per run" + (f", the task says {hours:g}" if hours else ""))
    hours = measured or hours
    if not hours or not plan.runs:
        return
    if account.world.windows:
        _fit_window(plan, hours)
    end = plan.start + timedelta(hours=hours * plan.runs)
    jobs = plan.left if plan.copies is None else min(plan.left, len(plan.copies))
    if plan.who:
        account.booked[(plan.who, kind)] += [end] * jobs
    if plan.activity in (1, 9) and plan.place is not None:
        account.made.append((end, plan.place, plan.recipe.product_id, plan.recipe.product_qty * plan.runs * jobs))
    elif plan.activity == 8:
        account._expect(plan.recipe.blueprint_id, end)
    elif plan.activity == 5:
        account._expect(plan.blueprint, end)


def _fit_window(plan: _Plan, hours: float) -> None:
    account, found, runs = plan.account, plan.found, plan.runs
    end = plan.start + timedelta(hours=hours * runs)
    if account.window(end):
        return
    most = _most_runs(plan)
    if most is None or most > runs or plan.activity == 8:
        spare = _spare_runs(plan)
        for step in range(1, math.floor(runs * RESIZE_SHARE) + 1):
            for n in (runs - step, runs + step):
                if n < 1 or (most is not None and n > most) or n > runs + spare:
                    continue
                fitted = plan.start + timedelta(hours=hours * n)
                if account.fits(fitted):
                    found.suggest("runs", n, f"started {account.show(plan.start)} it ends {account.show(fitted)}, in a "
                                             f"finish window; with {runs} runs {account.show(end)}")
                    plan.runs = n
                    return
        return
    if not (plan.task["due"] and plan.start > account.world.now):
        return
    window = account.window(plan.start)
    if window is None:
        return
    for step in range(1, 24 * 12):
        for start in (plan.start - timedelta(minutes=5 * step), plan.start + timedelta(minutes=5 * step)):
            if max(window[0], account.world.now) <= start < window[1] and account.fits(start + timedelta(hours=hours * runs)):
                found.changes.pop("due", None)
                found.suggest("due", iso(start), f"started {account.show(start)} it ends "
                                                 f"{account.show(start + timedelta(hours=hours * runs))}, in a finish "
                                                 f"window; started {account.show(plan.start)} it ends {account.show(end)}")
                plan.start = start
                return


def _most_runs(plan: _Plan) -> int | None:
    """The longest job the blueprint allows; None: any length. The plan's own runs when it is fixed."""
    if plan.activity in FROM_ORIGINAL:
        return plan.runs
    if plan.activity == 9:
        return None
    if not plan.copies:
        return plan.runs
    limits = [b["runs"] for b in plan.copies if b["runs"] is not None]
    return min(limits) if limits else None


def _spare_runs(plan: _Plan) -> int:
    """How many more runs per job the stock list allows; 0 when that is not known."""
    account = plan.account
    if plan.place is None or not account.snap.complete("assets"):
        return 0
    spare = None
    for t, q in _requirements(plan).items():
        per_run = max(q / plan.runs, 1e-9) * plan.left
        room = math.floor(account.available(plan.place, t, plan.start) / per_run)
        spare = room if spare is None else min(spare, room)
    return max(0, spare or 0)


# -- steps -----------------------------------------------------------------------------------------

def _step(task: Mapping[str, Any], found: Finding, account: _Account) -> None:
    check = {"delivered": _delivered, "stock": _in_stock, "refilled": _refilled}.get(task["done_when"])
    if check:
        check(task, found, account)


def _delivered(task: Mapping[str, Any], found: Finding, account: _Account) -> None:
    """Every job that has ended (by the planned time) is delivered. Before that time it only ends the step
    when something was delivered since, so a step planned for tonight does not close this morning."""
    snap, world = account.snap, account.world
    as_of = snap.as_of("jobs")
    who = world.character(task["who"])
    if not as_of or (task["who"] and who is None):
        found.notes.append("jobs could not be read" if not as_of else f"{task['who']} is not a stored character")
        return
    places = world.places_named(task["place"]) if task["place"] else None
    target = max(as_of, task["due"] or as_of)
    mine = [j for j in snap.jobs if who in (None, j.get("installer_id")) and (not places or j.get("facility_id") in places)]
    waiting = [j for j in mine if j.get("status") not in DONE and (j.get("end_date") or "") <= target]
    ended = [j for j in waiting if j["end_date"] <= as_of]
    if ended:
        found.notes.append(f"{len(ended)} finished job{'s' if len(ended) != 1 else ''} to deliver")
    if waiting:
        return
    since = any(j.get("status") == "delivered" and (j.get("completed_date") or "") >= task["created_at"] for j in mine)
    found.close = since or as_of >= (task["due"] or as_of)


def _in_stock(task: Mapping[str, Any], found: Finding, account: _Account) -> None:
    snap, world = account.snap, account.world
    if not snap.complete("assets"):
        found.notes.append("stock could not be read")
        return
    places = world.places_named(task["place"])
    if not places:
        found.notes.append("no known place matches \u201c" + task["place"] + "\u201d" if task["place"] else
                           "it needs a place to look for its items")
        return
    owner = f"char:{world.character(task['who'])}"
    # Somebody outside the site holds their own goods; inside it the stack may already be passed on.
    owners = world.pool_owners if not task["who"] or owner in world.pool_owners else {owner}
    short = []
    for item, count in parse_needs(task["needs"]):
        type_id = world.type_id(item)
        if type_id is None:
            found.notes.append(f"\u201c{item}\u201d is not an item name I know")
            return
        there = sum(account.held[(owner, place, type_id)] for owner in owners for place in places)
        if there < count:
            short.append(f"{count - there:,} {world.type_name(type_id)}")
    if short:
        found.notes.append(f"not there yet: {', '.join(short[:4])}" + (f" and {len(short) - 4} more" if len(short) > 4 else ""))
    elif all(account.trusted("assets", place) for place in places):
        found.close = True
    else:
        found.notes.append("everything is there in a stock list older than the last installs; checked again later")


def _refilled(task: Mapping[str, Any], found: Finding, account: _Account) -> None:
    """No factory colony of the character (or of the products the title names) runs dry soon."""
    world = account.world
    if world.colonies is None:
        found.notes.append("colonies could not be read")
        return
    mine = [c for c in world.colonies if c.get("kind") == "factory"
            and (not task["who"] or (c.get("character_name") or "").casefold() == task["who"].casefold())]
    title = task["title"].casefold()
    named = [c for c in mine if any(p.casefold() in title for p in c.get("products") or [])]
    mine = named or mine
    if not mine:
        found.notes.append("no factory colony matches")
        return
    if any(not c.get("dry_at") for c in mine):
        dry = world.now
    else:
        dry = min(parse_iso(c["dry_at"]) for c in mine)
    if dry > account.start(task) + REFILL_MARGIN:
        found.close = True
        return
    found.notes.append(f"{len(mine)} colon{'ies' if len(mine) != 1 else 'y'}; the first "
                       + (f"runs dry {account.show(dry)}" if dry > world.now else "has run dry"))
    if dry > world.now and (not task["due"] or parse_iso(task["due"]) > dry) and world.windows:
        # the last session before the first one runs dry
        local, best = dry.astimezone(world.tz), None
        for day in (-1, 0):
            for lo, _hi in world.windows:
                moment = local.replace(hour=lo // 60 % 24, minute=lo % 60, second=0, microsecond=0) + timedelta(days=day)
                if world.now < moment <= dry and (best is None or moment > best):
                    best = moment
        if best is not None:
            found.suggest("due", iso(best), f"the first runs dry {account.show(dry)}")
